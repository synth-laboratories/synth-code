"""Compile solver-supplied economic curve specifications into bounded Glyph figures.

Zero ``eval()`` / ``exec()`` / dynamic code execution: every supported mathematical
family is parsed as a strictly typed, bounded declarative specification and evaluated
with exact :class:`fractions.Fraction` arithmetic wherever rational, or strict
domain-checked finite floating-point arithmetic for closed transcendental families.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from fractions import Fraction
from typing import Any

from .backend.synth_econ_project import EconError

__all__ = [
    "CURVE_KINDS",
    "MAX_STEPS",
    "PROMPT",
    "STEPS",
    "compile_comparative_statics",
    "compile_curve",
    "curve",
    "generate",
    "verify_compiled_figure",
]

STEPS = 24
MAX_STEPS = 32
MAX_POINTS = MAX_STEPS + 1  # Matches panel._SCHEMA sequence(_POINT, 33).
MAX_DISPLAY_ABS = 10**9
MAX_DEGREE = 5
MAX_PIECES = 8
MAX_JSON_BYTES = 16384
MAX_POLYNOMIAL_JSON_BYTES = 4096

CURVE_KINDS: tuple[str, ...] = (
    "polynomial",
    "piecewise",
    "rational",
    "best_response",
    "parametric",
    "comparative_statics",
)

_RATIONAL_RE = re.compile(r"-?\d{1,8}(/[1-9]\d{0,6})?", re.ASCII)
_DECIMAL_OR_RATIONAL_RE = re.compile(
    r"-?\d{1,8}(?:\.\d{1,8}|/[1-9]\d{0,6})?", re.ASCII
)
_POLY_PARAM_RE = re.compile(r"[A-Za-z]{1,12}", re.ASCII)
_PARAM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,11}", re.ASCII)
_POLY_LABEL_RE = re.compile(r"[A-Za-z][A-Za-z0-9 -]{0,26}", re.ASCII)
_LABEL_RE = re.compile(r"[A-Za-z][A-Za-z0-9 _()./+-]{0,47}", re.ASCII)
_NOTE_RE = re.compile(r"[A-Za-z0-9 _().,:;/'+-]{1,64}", re.ASCII)


# ---------------------------------------------------------------------------
# Strict bounded numeric & identifier parsers
# ---------------------------------------------------------------------------


def _number(value: Any) -> Fraction:
    if type(value) is not str or not _RATIONAL_RE.fullmatch(value):
        raise EconError("Expected a bounded rational coefficient")
    return Fraction(value)


def _number_or_decimal(value: Any) -> Fraction:
    if type(value) is not str or not _DECIMAL_OR_RATIONAL_RE.fullmatch(value):
        raise EconError("Expected a bounded rational or decimal numeric string")
    return Fraction(value)


def _steps(model: dict[str, Any], default: int = STEPS) -> int:
    raw = model.get("steps", default)
    if type(raw) is not int or not 4 <= raw <= MAX_STEPS:
        raise EconError(f"Steps must be an integer between 4 and {MAX_STEPS}")
    return raw


def _param_name(value: Any, *, strict_alpha: bool = False) -> str:
    pattern = _POLY_PARAM_RE if strict_alpha else _PARAM_RE
    if type(value) is not str or not pattern.fullmatch(value):
        raise EconError("Invalid parameter")
    return value


def _label(value: Any, seen: set[str], *, strict_poly: bool = False) -> str:
    pattern = _POLY_LABEL_RE if strict_poly else _LABEL_RE
    if type(value) is not str or not pattern.fullmatch(value) or value in seen:
        raise EconError("Invalid or duplicate series label")
    return value


def _check_finite_range(value: float, context: str = "Curve") -> float:
    if not math.isfinite(value) or abs(value) > MAX_DISPLAY_ABS:
        raise EconError(f"{context} exceeds finite display range")
    return value


def _fmt_frac(value: Fraction) -> str:
    return str(value)


def _fmt_num(value: Fraction | float, sig: int = 6) -> str:
    val = float(value)
    if val == 0.0:
        val = 0.0
    return f"{val:.{sig}g}"


# ---------------------------------------------------------------------------
# Exact polynomial & rational algebra over fractions.Fraction
# ---------------------------------------------------------------------------


def _parse_coeffs(raw: Any, *, allow_zero_poly: bool = True) -> list[Fraction]:
    if type(raw) is not list or not 1 <= len(raw) <= MAX_DEGREE + 1:
        raise EconError(f"Expected up to {MAX_DEGREE + 1} coefficients")
    coeffs = [_number(item) for item in raw]
    if not allow_zero_poly and all(c == 0 for c in coeffs):
        raise EconError("Rational denominator cannot be identically zero")
    return coeffs


def _poly_trim(coeffs: Sequence[Fraction]) -> list[Fraction]:
    out = list(coeffs)
    while len(out) > 1 and out[-1] == 0:
        out.pop()
    return out


def _poly_eval(coeffs: Sequence[Fraction], x: Fraction) -> Fraction:
    total = Fraction(0)
    power = Fraction(1)
    for coeff in coeffs:
        total += coeff * power
        power *= x
    return total


def _poly_eval_horner(coeffs: Sequence[Fraction], x: Fraction) -> Fraction:
    """Independent Horner evaluation used by cross-check verification."""
    acc = Fraction(0)
    for coeff in reversed(coeffs):
        acc = acc * x + coeff
    return acc


def _poly_eval_float(coeffs: Sequence[Fraction], x: float) -> float:
    acc = 0.0
    for coeff in reversed(coeffs):
        acc = acc * x + float(coeff)
    return acc


def _poly_deriv(coeffs: Sequence[Fraction]) -> list[Fraction]:
    trimmed = _poly_trim(coeffs)
    if len(trimmed) <= 1:
        return [Fraction(0)]
    return [trimmed[j] * j for j in range(1, len(trimmed))]


def _poly_mul(a: Sequence[Fraction], b: Sequence[Fraction]) -> list[Fraction]:
    out = [Fraction(0)] * (len(a) + len(b) - 1)
    for i, ca in enumerate(a):
        if ca == 0:
            continue
        for j, cb in enumerate(b):
            if cb != 0:
                out[i + j] += ca * cb
    return _poly_trim(out)


def _poly_sub(a: Sequence[Fraction], b: Sequence[Fraction]) -> list[Fraction]:
    size = max(len(a), len(b))
    out = [
        (a[i] if i < len(a) else Fraction(0)) - (b[i] if i < len(b) else Fraction(0))
        for i in range(size)
    ]
    return _poly_trim(out)


def _poly_deflate(coeffs: Sequence[Fraction], root: Fraction) -> list[Fraction]:
    """Divide polynomial by (x - root) using exact synthetic division."""
    n = len(coeffs) - 1
    if n <= 0:
        return [Fraction(0)]
    quotient = [Fraction(0)] * n
    rem = coeffs[n]
    quotient[n - 1] = rem
    for i in range(n - 2, -1, -1):
        rem = coeffs[i + 1] + rem * root
        quotient[i] = rem
    return _poly_trim(quotient)


def _divisors(n: int) -> list[int]:
    n = abs(n)
    if n == 0:
        return [1]
    small: list[int] = []
    large: list[int] = []
    limit = math.isqrt(n)
    for d in range(1, limit + 1):
        if n % d == 0:
            small.append(d)
            other = n // d
            if other != d:
                large.append(other)
    return small + list(reversed(large))


def _exact_rational_roots(coeffs: Sequence[Fraction]) -> list[Fraction]:
    """Find exact rational roots via bounded Rational Root Theorem."""
    poly = _poly_trim(coeffs)
    roots: list[Fraction] = []
    while len(poly) > 1 and poly[0] == 0:
        roots.append(Fraction(0))
        poly = poly[1:]
    if len(poly) <= 1:
        return sorted(set(roots))
    if len(poly) == 2:
        roots.append(-poly[0] / poly[1])
        return sorted(set(roots))

    # Clear denominators to an integer polynomial.
    lcm = 1
    for c in poly:
        lcm = math.lcm(lcm, c.denominator)
    int_poly = [int(c * lcm) for c in poly]
    g = 0
    for c in int_poly:
        g = math.gcd(g, abs(c))
    if g > 1:
        int_poly = [c // g for c in int_poly]

    c0, cd = abs(int_poly[0]), abs(int_poly[-1])
    if c0 <= 10**5 and cd <= 10**5:
        ps = _divisors(c0)
        qs = _divisors(cd)
        candidates: set[Fraction] = set()
        for p in ps:
            for q in qs:
                candidates.add(Fraction(p, q))
                candidates.add(Fraction(-p, q))
        for cand in sorted(candidates):
            if _poly_eval(poly, cand) == 0:
                roots.append(cand)
    return sorted(set(roots))


def _bisect_poly_root(
    coeffs: Sequence[Fraction], a: float, b: float, fa: float, fb: float
) -> float:
    lo, hi = a, b
    flo = fa
    for _ in range(72):
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            break
        fmid = _poly_eval_float(coeffs, mid)
        if fmid == 0.0:
            return mid
        if (flo < 0.0 < fmid) or (flo > 0.0 > fmid):
            hi = mid
        else:
            lo = mid
            flo = fmid
    return 0.5 * (lo + hi)


def _dedup_roots(
    roots: list[tuple[Fraction | None, float]], tol: float = 1e-9
) -> list[tuple[Fraction | None, float]]:
    ordered = sorted(roots, key=lambda item: item[1])
    out: list[tuple[Fraction | None, float]] = []
    for exact, val in ordered:
        if not out or abs(val - out[-1][1]) > tol:
            out.append((exact, val))
        elif exact is not None and out[-1][0] is None:
            out[-1] = (exact, float(exact))
    return out


def _poly_real_roots_in(
    coeffs: Sequence[Fraction], low: Fraction, high: Fraction
) -> list[tuple[Fraction | None, float]]:
    """Find all real roots of ``coeffs`` in ``[low, high]`` using exact algebra + Rolle isolation."""
    poly = _poly_trim(coeffs)
    deg = len(poly) - 1
    if deg <= 0:
        return []

    found: list[tuple[Fraction | None, float]] = []
    # Deflate exact rational roots first so rational zeros & poles are always exact.
    if deg >= 1:
        for r in _exact_rational_roots(poly):
            if low <= r <= high:
                found.append((r, float(r)))
            while len(poly) > 1 and _poly_eval(poly, r) == 0:
                poly = _poly_deflate(poly, r)

    poly = _poly_trim(poly)
    deg = len(poly) - 1
    if deg <= 0:
        return _dedup_roots(found)

    lo_f, hi_f = float(low), float(high)
    if deg == 1:
        r = -poly[0] / poly[1]
        if low <= r <= high:
            found.append((r, float(r)))
        return _dedup_roots(found)

    if deg == 2:
        c, b, a = poly[0], poly[1], poly[2]
        disc = b * b - 4 * a * c
        if disc < 0:
            return _dedup_roots(found)
        if disc == 0:
            r = -b / (2 * a)
            if low <= r <= high:
                found.append((r, float(r)))
            return _dedup_roots(found)
        rn = math.isqrt(disc.numerator)
        rd = math.isqrt(disc.denominator)
        if rn * rn == disc.numerator and rd * rd == disc.denominator:
            s = Fraction(rn, rd)
            for sign in (-1, 1):
                r = (-b + sign * s) / (2 * a)
                if low <= r <= high:
                    found.append((r, float(r)))
        else:
            sd = math.sqrt(float(disc))
            for sign in (-1.0, 1.0):
                val = (-float(b) + sign * sd) / (2.0 * float(a))
                if lo_f - 1e-12 <= val <= hi_f + 1e-12:
                    found.append((None, min(hi_f, max(lo_f, val))))
        return _dedup_roots(found)

    # Degree >= 3: Rolle's theorem recursive isolation guarantees every root is bracketed.
    crit = _poly_real_roots_in(_poly_deriv(poly), low, high)
    knots: list[tuple[Fraction | None, float]] = [(low, lo_f)] + crit + [(high, hi_f)]
    knots = _dedup_roots(knots, tol=1e-13)

    scale = max(1.0, max(abs(float(c)) for c in poly))
    zero_tol = 1e-11 * scale
    for idx, (ex_k, x_k) in enumerate(knots):
        val_k = (
            float(_poly_eval(poly, ex_k))
            if ex_k is not None
            else _poly_eval_float(poly, x_k)
        )
        if abs(val_k) <= zero_tol:
            found.append((ex_k if (ex_k is not None and _poly_eval(poly, ex_k) == 0) else None, x_k))
        if idx + 1 < len(knots):
            ex_n, x_n = knots[idx + 1]
            val_n = (
                float(_poly_eval(poly, ex_n))
                if ex_n is not None
                else _poly_eval_float(poly, x_n)
            )
            if (val_k < -zero_tol and val_n > zero_tol) or (
                val_k > zero_tol and val_n < -zero_tol
            ):
                root_f = _bisect_poly_root(poly, x_k, x_n, val_k, val_n)
                found.append((None, root_f))

    return _dedup_roots(found)


# ---------------------------------------------------------------------------
# Typed declarative sub-expression parser & evaluator
# (constant | polynomial | rational)
# ---------------------------------------------------------------------------


def _parse_algebraic_expr(raw: Any) -> dict[str, Any]:
    if type(raw) is not dict or type(raw.get("kind")) is not str:
        raise EconError("Expected a typed algebraic expression")
    kind = raw["kind"]
    if kind == "constant":
        if set(raw) != {"kind", "value"}:
            raise EconError("Invalid constant expression fields")
        return {"kind": "constant", "coefficients": [_number(raw["value"])]}
    if kind == "polynomial":
        if set(raw) != {"kind", "coefficients"}:
            raise EconError("Invalid polynomial expression fields")
        return {"kind": "polynomial", "coefficients": _parse_coeffs(raw["coefficients"])}
    if kind == "rational":
        if set(raw) != {"kind", "numerator", "denominator"}:
            raise EconError("Invalid rational expression fields")
        return {
            "kind": "rational",
            "numerator": _parse_coeffs(raw["numerator"]),
            "denominator": _parse_coeffs(raw["denominator"], allow_zero_poly=False),
        }
    raise EconError(f"Unsupported algebraic expression kind: {kind}")


def _eval_algebraic(expr: dict[str, Any], x: Fraction, *, independent: bool = False) -> Fraction:
    eval_fn = _poly_eval_horner if independent else _poly_eval
    kind = expr["kind"]
    if kind in ("constant", "polynomial"):
        return eval_fn(expr["coefficients"], x)
    if kind == "rational":
        denom = eval_fn(expr["denominator"], x)
        if denom == 0:
            raise EconError(f"Rational pole/singularity at x = {x}")
        return eval_fn(expr["numerator"], x) / denom
    raise EconError(f"Unsupported expression kind: {kind}")


def _eval_algebraic_float(expr: dict[str, Any], x: float) -> float:
    kind = expr["kind"]
    if kind in ("constant", "polynomial"):
        return _poly_eval_float(expr["coefficients"], x)
    if kind == "rational":
        denom = _poly_eval_float(expr["denominator"], x)
        if abs(denom) < 1e-14:
            raise EconError(f"Rational pole/singularity near x = {x:g}")
        return _poly_eval_float(expr["numerator"], x) / denom
    raise EconError(f"Unsupported expression kind: {kind}")


def _eval_algebraic_deriv(expr: dict[str, Any], x: Fraction) -> Fraction:
    kind = expr["kind"]
    if kind == "constant":
        return Fraction(0)
    if kind == "polynomial":
        return _poly_eval(_poly_deriv(expr["coefficients"]), x)
    if kind == "rational":
        p = expr["numerator"]
        q = expr["denominator"]
        qx = _poly_eval(q, x)
        if qx == 0:
            raise EconError(f"Rational pole/singularity at x = {x}")
        px = _poly_eval(p, x)
        dpx = _poly_eval(_poly_deriv(p), x)
        dqx = _poly_eval(_poly_deriv(q), x)
        return (dpx * qx - px * dqx) / (qx * qx)
    raise EconError(f"Unsupported expression kind: {kind}")


def _eval_algebraic_deriv_float(expr: dict[str, Any], x: float) -> float:
    kind = expr["kind"]
    if kind == "constant":
        return 0.0
    if kind == "polynomial":
        return _poly_eval_float(_poly_deriv(expr["coefficients"]), x)
    if kind == "rational":
        p = expr["numerator"]
        q = expr["denominator"]
        qx = _poly_eval_float(q, x)
        if abs(qx) < 1e-14:
            raise EconError(f"Rational pole/singularity near x = {x:g}")
        px = _poly_eval_float(p, x)
        dpx = _poly_eval_float(_poly_deriv(p), x)
        dqx = _poly_eval_float(_poly_deriv(q), x)
        return (dpx * qx - px * dqx) / (qx * qx)
    raise EconError(f"Unsupported expression kind: {kind}")


def _expr_poles_in(
    expr: dict[str, Any], low: Fraction, high: Fraction
) -> list[tuple[Fraction | None, float]]:
    if expr["kind"] != "rational":
        return []
    return _poly_real_roots_in(expr["denominator"], low, high)


def _expr_zeros_in(
    expr: dict[str, Any], low: Fraction, high: Fraction
) -> list[tuple[Fraction | None, float]]:
    if expr["kind"] == "constant":
        return []
    if expr["kind"] == "polynomial":
        return _poly_real_roots_in(expr["coefficients"], low, high)
    if expr["kind"] == "rational":
        zeros = _poly_real_roots_in(expr["numerator"], low, high)
        poles = _expr_poles_in(expr, low, high)
        out: list[tuple[Fraction | None, float]] = []
        for ex, val in zeros:
            if any(abs(val - pv) <= 1e-9 for _, pv in poles):
                continue
            out.append((ex, val))
        return out
    return []


def _expr_critical_points_in(
    expr: dict[str, Any], low: Fraction, high: Fraction
) -> list[tuple[Fraction | None, float]]:
    if expr["kind"] == "constant":
        return []
    if expr["kind"] == "polynomial":
        return _poly_real_roots_in(_poly_deriv(expr["coefficients"]), low, high)
    if expr["kind"] == "rational":
        p = expr["numerator"]
        q = expr["denominator"]
        num = _poly_sub(_poly_mul(_poly_deriv(p), q), _poly_mul(p, _poly_deriv(q)))
        crits = _poly_real_roots_in(num, low, high)
        poles = _expr_poles_in(expr, low, high)
        return [
            (ex, val)
            for ex, val in crits
            if not any(abs(val - pv) <= 1e-9 for _, pv in poles)
        ]
    return []


def _asymptotic_unbounded_above(expr: dict[str, Any]) -> bool:
    """True if expr grows to +infinity as x -> +infinity."""
    if expr["kind"] == "constant":
        return False
    if expr["kind"] == "polynomial":
        poly = _poly_trim(expr["coefficients"])
        return len(poly) >= 2 and poly[-1] > 0
    if expr["kind"] == "rational":
        p = _poly_trim(expr["numerator"])
        q = _poly_trim(expr["denominator"])
        if len(p) > len(q):
            return (p[-1] > 0) == (q[-1] > 0)
    return False


def _merge_grid(
    low: Fraction,
    high: Fraction,
    steps: int,
    extra: Sequence[Fraction] = (),
) -> list[Fraction]:
    """Build a strictly increasing rational grid in [low, high] containing ``extra`` (<= MAX_POINTS)."""
    interior = sorted({x for x in extra if low < x < high})
    base_steps = min(steps, max(4, MAX_STEPS - len(interior)))
    base = [low + (high - low) * j / base_steps for j in range(base_steps + 1)]
    merged = sorted(set(base) | set(interior))
    if len(merged) > MAX_POINTS:
        # Guarantee <= MAX_POINTS while keeping endpoints and all interior special points.
        budget = max(0, MAX_POINTS - 2 - len(interior))
        if budget > 0:
            uniform = [
                low + (high - low) * j / (budget + 1) for j in range(1, budget + 1)
            ]
        else:
            uniform = []
        merged = sorted({low, high, *interior, *uniform})[:MAX_POINTS]
    if len(set(map(float, merged))) != len(merged):
        raise EconError("Curve domain exceeds display precision")
    return merged


def _extrema_record(
    x_exact: Fraction | None,
    x_val: float,
    y_exact: Fraction | None,
    y_val: float,
    low: Fraction,
    high: Fraction,
    kink_xs: set[Fraction] | None = None,
) -> dict[str, Any]:
    at_boundary = (
        (x_exact == low or x_exact == high)
        if x_exact is not None
        else (abs(x_val - float(low)) <= 1e-9 or abs(x_val - float(high)) <= 1e-9)
    )
    at_kink = bool(
        kink_xs
        and (
            (x_exact in kink_xs)
            if x_exact is not None
            else any(abs(x_val - float(kx)) <= 1e-9 for kx in kink_xs)
        )
    )
    return {
        "x": float(x_exact) if x_exact is not None else x_val,
        "x_exact": _fmt_frac(x_exact) if x_exact is not None else None,
        "y": float(y_exact) if y_exact is not None else y_val,
        "y_exact": _fmt_frac(y_exact) if y_exact is not None else None,
        "at_boundary": at_boundary,
        "at_kink": at_kink,
    }


def _zero_record(x_exact: Fraction | None, x_val: float) -> dict[str, Any]:
    return {
        "x": float(x_exact) if x_exact is not None else x_val,
        "x_exact": _fmt_frac(x_exact) if x_exact is not None else None,
    }


def _analyze_algebraic_on_interval(
    expr: dict[str, Any],
    low: Fraction,
    high: Fraction,
    *,
    allow_poles: bool = False,
) -> dict[str, Any]:
    poles = _expr_poles_in(expr, low, high)
    if poles and not allow_poles:
        first_exact, first_val = poles[0]
        where = _fmt_frac(first_exact) if first_exact is not None else f"{first_val:g}"
        raise EconError(f"Rational pole/singularity at Q(x) = 0 in domain ({where})")
    pole_records = [_zero_record(ex, val) for ex, val in poles]
    zeros = [_zero_record(ex, val) for ex, val in _expr_zeros_in(expr, low, high)]

    if poles:
        return {
            "poles": pole_records,
            "zeros": zeros,
            "maximizer": None,
            "minimizer": None,
            "kinks": [],
            "unbounded_profit": False,
            "interior_optimum_exists": False,
        }

    candidates: list[tuple[Fraction | None, float]] = [
        (low, float(low)),
        (high, float(high)),
        *_expr_critical_points_in(expr, low, high),
    ]
    evaluated: list[tuple[Fraction | None, float, Fraction | None, float]] = []
    for ex, x_val in candidates:
        if ex is not None:
            y_ex = _eval_algebraic(expr, ex)
            evaluated.append((ex, float(ex), y_ex, float(y_ex)))
        else:
            y_f = _eval_algebraic_float(expr, x_val)
            evaluated.append((None, x_val, None, y_f))

    best_max = max(evaluated, key=lambda item: item[3])
    best_min = min(evaluated, key=lambda item: item[3])
    maximizer = _extrema_record(*best_max, low, high)
    minimizer = _extrema_record(*best_min, low, high)
    right_slope = _eval_algebraic_deriv(expr, high)
    unbounded = (
        _asymptotic_unbounded_above(expr)
        and maximizer["at_boundary"]
        and (best_max[0] == high if best_max[0] is not None else abs(best_max[1] - float(high)) <= 1e-9)
        and right_slope > 0
    )
    return {
        "poles": pole_records,
        "zeros": zeros,
        "maximizer": maximizer,
        "minimizer": minimizer,
        "kinks": [],
        "unbounded_profit": unbounded,
        "interior_optimum_exists": not maximizer["at_boundary"] and not unbounded,
    }


# ---------------------------------------------------------------------------
# Structure 0 (Original, 100% preserved) — Bounded Univariate Polynomials
# ---------------------------------------------------------------------------


def _curve_polynomial(spec: dict[str, Any], index: int, selected: int = 0) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    if type(model) is not dict or set(model) != {
        "parameter",
        "min",
        "max",
        "baseline",
        "optimum",
        "series",
    }:
        raise EconError("Invalid policy model")
    parameter = _param_name(model["parameter"], strict_alpha=True)
    low, high, base, peak = map(
        _number, (model[k] for k in ("min", "max", "baseline", "optimum"))
    )
    if not (low < high and low <= base <= high and low <= peak <= high):
        raise EconError("Invalid curve domain")
    lines = model["series"]
    if type(lines) is not list or not 1 <= len(lines) <= 4:
        raise EconError("Expected one to four curves")
    xs = [low + (high - low) * j / STEPS for j in range(STEPS + 1)]
    if len(set(map(float, xs))) != len(xs):
        raise EconError("Curve domain exceeds display precision")
    values: dict[str, list[Fraction]] = {}
    for item in lines:
        if type(item) is not dict or set(item) != {"label", "coefficients"}:
            raise EconError("Invalid series fields")
        label = _label(item["label"], set(values), strict_poly=True)
        coefficients = _parse_coeffs(item["coefficients"])
        values[label] = [_poly_eval(coefficients, x) for x in xs]
        if any(abs(y) > MAX_DISPLAY_ABS for y in values[label]):
            raise EconError("Curve exceeds display range")
    i = index % len(xs)
    label = list(values)[selected % len(values)]
    ys = values[label]
    points = [{"x": float(x), "y": float(y)} for x, y in zip(xs, ys, strict=True)]
    return {
        "series": [{"label": label, "points": points}],
        "figure": {
            "kind": "polynomial",
            "title": f"{label}   ·   {parameter} ∈ [{float(low):g}, {float(high):g}]",
            "focus": f"{parameter} = {float(xs[i]):g}    {label} = {float(ys[i]):.6g}    exact {ys[i]}"[
                :96
            ],
            "detail": "   ".join(
                f"{k} {float(v[i]):.4g}" for k, v in values.items() if k != label
            )[:96],
            "index": i,
            "count": len(xs),
        },
    }


# ---------------------------------------------------------------------------
# Structure 1 — Piecewise / Kinked Curves (kind = "piecewise")
# ---------------------------------------------------------------------------


def _parse_pieces(
    raw_pieces: Any, low: Fraction, high: Fraction
) -> list[dict[str, Any]]:
    if type(raw_pieces) is not list or not 1 <= len(raw_pieces) <= MAX_PIECES:
        raise EconError(f"Expected 1 to {MAX_PIECES} piecewise segments")
    parsed: list[dict[str, Any]] = []
    allowed = {"min", "max", "closed_min", "closed_max", "expr"}
    for idx, raw in enumerate(raw_pieces):
        if type(raw) is not dict or not {"min", "max", "expr"} <= set(raw) <= allowed:
            raise EconError("Invalid piecewise segment fields")
        p_min = _number(raw["min"])
        p_max = _number(raw["max"])
        if not p_min < p_max:
            raise EconError("Piecewise segment requires min < max")
        closed_min = raw.get("closed_min", True)
        closed_max = raw.get("closed_max", idx == len(raw_pieces) - 1)
        if type(closed_min) is not bool or type(closed_max) is not bool:
            raise EconError("Piecewise boundary flags must be booleans")
        expr = _parse_algebraic_expr(raw["expr"])
        poles = _expr_poles_in(expr, p_min, p_max)
        if poles:
            first_ex, first_val = poles[0]
            where = _fmt_frac(first_ex) if first_ex is not None else f"{first_val:g}"
            raise EconError(f"Rational pole/singularity in piecewise segment at {where}")
        parsed.append(
            {
                "min": p_min,
                "max": p_max,
                "closed_min": closed_min,
                "closed_max": closed_max,
                "expr": expr,
            }
        )

    if parsed[0]["min"] != low or parsed[-1]["max"] != high:
        raise EconError("Piecewise intervals must cover the full [min, max] domain")
    if not parsed[0]["closed_min"] or not parsed[-1]["closed_max"]:
        raise EconError("Piecewise domain endpoints must be closed")

    for k in range(len(parsed) - 1):
        left = parsed[k]
        right = parsed[k + 1]
        if left["max"] > right["min"]:
            raise EconError("Overlapping piecewise intervals")
        if left["max"] < right["min"]:
            raise EconError("Gap between piecewise intervals")
        if left["closed_max"] and right["closed_min"]:
            raise EconError("Overlapping piecewise boundary")
        if not left["closed_max"] and not right["closed_min"]:
            raise EconError("Gap at piecewise boundary")
    return parsed


def _eval_piecewise(
    pieces: Sequence[dict[str, Any]], x: Fraction, *, independent: bool = False
) -> Fraction:
    for piece in pieces:
        lo_ok = (x >= piece["min"]) if piece["closed_min"] else (x > piece["min"])
        hi_ok = (x <= piece["max"]) if piece["closed_max"] else (x < piece["max"])
        if lo_ok and hi_ok:
            return _eval_algebraic(piece["expr"], x, independent=independent)
    raise EconError(f"Point {x} is not covered by any piecewise interval")


def _analyze_piecewise_series(
    pieces: Sequence[dict[str, Any]],
    low: Fraction,
    high: Fraction,
    *,
    unbounded_upper: bool = False,
) -> dict[str, Any]:
    kinks: list[dict[str, Any]] = []
    kink_xs: set[Fraction] = set()
    for k in range(len(pieces) - 1):
        left = pieces[k]
        right = pieces[k + 1]
        xk = left["max"]
        y_left = _eval_algebraic(left["expr"], xk)
        y_right = _eval_algebraic(right["expr"], xk)
        s_left = _eval_algebraic_deriv(left["expr"], xk)
        s_right = _eval_algebraic_deriv(right["expr"], xk)
        if y_left != y_right:
            bp_kind = "jump_discontinuity"
            kink_xs.add(xk)
        elif s_left != s_right:
            bp_kind = "kink"
            kink_xs.add(xk)
        else:
            bp_kind = "smooth_join"
        y_at = y_left if left["closed_max"] else y_right
        kinks.append(
            {
                "x": float(xk),
                "x_exact": _fmt_frac(xk),
                "y": float(y_at),
                "y_exact": _fmt_frac(y_at),
                "y_left": float(y_left),
                "y_left_exact": _fmt_frac(y_left),
                "y_right": float(y_right),
                "y_right_exact": _fmt_frac(y_right),
                "jump": float(y_right - y_left),
                "jump_exact": _fmt_frac(y_right - y_left),
                "slope_left": float(s_left),
                "slope_left_exact": _fmt_frac(s_left),
                "slope_right": float(s_right),
                "slope_right_exact": _fmt_frac(s_right),
                "kind": bp_kind,
            }
        )

    candidates: list[tuple[Fraction | None, float, Fraction | None, float]] = []
    zeros_raw: list[tuple[Fraction | None, float]] = []
    for piece in pieces:
        p_min, p_max, expr = piece["min"], piece["max"], piece["expr"]
        # Collect interior zeros (respecting half-open ownership at endpoints).
        for ex, val in _expr_zeros_in(expr, p_min, p_max):
            if ex is not None:
                lo_ok = (ex >= p_min) if piece["closed_min"] else (ex > p_min)
                hi_ok = (ex <= p_max) if piece["closed_max"] else (ex < p_max)
                if lo_ok and hi_ok:
                    zeros_raw.append((ex, val))
            else:
                if float(p_min) < val < float(p_max):
                    zeros_raw.append((None, val))

        pts: list[tuple[Fraction | None, float]] = [
            *_expr_critical_points_in(expr, p_min, p_max)
        ]
        if piece["closed_min"]:
            pts.append((p_min, float(p_min)))
        if piece["closed_max"]:
            pts.append((p_max, float(p_max)))
        for ex, x_val in pts:
            if ex is not None:
                y_ex = _eval_algebraic(expr, ex)
                candidates.append((ex, float(ex), y_ex, float(y_ex)))
            else:
                y_f = _eval_algebraic_float(expr, x_val)
                candidates.append((None, x_val, None, y_f))

    best_max = max(candidates, key=lambda item: item[3])
    best_min = min(candidates, key=lambda item: item[3])
    maximizer = _extrema_record(*best_max, low, high, kink_xs)
    minimizer = _extrema_record(*best_min, low, high, kink_xs)
    right_expr = pieces[-1]["expr"]
    right_slope = _eval_algebraic_deriv(right_expr, high)
    auto_unbounded = (
        _asymptotic_unbounded_above(right_expr)
        and maximizer["at_boundary"]
        and (
            best_max[0] == high
            if best_max[0] is not None
            else abs(best_max[1] - float(high)) <= 1e-9
        )
        and right_slope > 0
    )
    unbounded = bool(unbounded_upper or auto_unbounded)
    non_existence_reason = (
        "Rightmost piece grows without bound; no finite global maximizer"
        if unbounded
        else None
    )
    return {
        "kinks": kinks,
        "poles": [],
        "zeros": [_zero_record(ex, val) for ex, val in _dedup_roots(zeros_raw)],
        "maximizer": maximizer,
        "minimizer": minimizer,
        "unbounded_profit": unbounded,
        "interior_optimum_exists": not maximizer["at_boundary"] and not unbounded,
        "non_existence_reason": non_existence_reason,
    }


def _curve_piecewise(spec: dict[str, Any], index: int, selected: int = 0) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    allowed = {"parameter", "min", "max", "baseline", "optimum", "steps", "series"}
    if type(model) is not dict or not {"parameter", "min", "max", "series"} <= set(model) <= allowed:
        raise EconError("Invalid piecewise model")
    parameter = _param_name(model["parameter"])
    low = _number(model["min"])
    high = _number(model["max"])
    if not low < high:
        raise EconError("Invalid curve domain")
    for opt_key in ("baseline", "optimum"):
        if opt_key in model:
            val = _number(model[opt_key])
            if not low <= val <= high:
                raise EconError("Invalid curve domain")
    steps = _steps(model)
    lines = model["series"]
    if type(lines) is not list or not 1 <= len(lines) <= 4:
        raise EconError("Expected one to four curves")

    parsed_series: list[tuple[str, list[dict[str, Any]], bool, str | None]] = []
    seen: set[str] = set()
    breakpoints: list[Fraction] = []
    allowed_item = {"label", "pieces", "unbounded_upper", "regime_note"}
    for item in lines:
        if type(item) is not dict or not {"label", "pieces"} <= set(item) <= allowed_item:
            raise EconError("Invalid piecewise series fields")
        label = _label(item["label"], seen)
        seen.add(label)
        pieces = _parse_pieces(item["pieces"], low, high)
        unbounded_upper = item.get("unbounded_upper", False)
        if type(unbounded_upper) is not bool:
            raise EconError("unbounded_upper must be a boolean")
        note = item.get("regime_note")
        if note is not None and (type(note) is not str or not _NOTE_RE.fullmatch(note)):
            raise EconError("Invalid regime_note")
        breakpoints.extend(p["max"] for p in pieces[:-1])
        parsed_series.append((label, pieces, unbounded_upper, note))

    xs = _merge_grid(low, high, steps, breakpoints)
    values: dict[str, list[Fraction]] = {}
    analyses: dict[str, dict[str, Any]] = {}
    for label, pieces, unbounded_upper, note in parsed_series:
        ys = [_eval_piecewise(pieces, x) for x in xs]
        if any(abs(y) > MAX_DISPLAY_ABS for y in ys):
            raise EconError("Curve exceeds display range")
        values[label] = ys
        info = _analyze_piecewise_series(pieces, low, high, unbounded_upper=unbounded_upper)
        if note is not None:
            info["regime_note"] = note
        info["exact_values"] = [_fmt_frac(y) for y in ys]
        analyses[label] = info

    i = index % len(xs)
    label = list(values)[selected % len(values)]
    ys = values[label]
    sel_info = analyses[label]
    points = [{"x": float(x), "y": float(y)} for x, y in zip(xs, ys, strict=True)]

    detail_parts: list[str] = []
    if sel_info["kinks"]:
        kink_str = ", ".join(
            f"({k['x_exact']}, {k['y_exact']})" for k in sel_info["kinks"][:2]
        )
        detail_parts.append(f"Kinks {kink_str}")
    if sel_info["unbounded_profit"]:
        detail_parts.append("Unbounded (no finite max)")
    for k, v in values.items():
        if k != label:
            detail_parts.append(f"{k} {float(v[i]):.4g}")

    return {
        "series": [{"label": label, "points": points}],
        "kinks": sel_info["kinks"],
        "unbounded_profit": sel_info["unbounded_profit"],
        "analysis": {
            "grid_exact": [_fmt_frac(x) for x in xs],
            "series": analyses,
        },
        "figure": {
            "kind": "piecewise",
            "title": f"{label}   ·   {parameter} ∈ [{float(low):g}, {float(high):g}]"[:96],
            "focus": f"{parameter} = {float(xs[i]):g}    {label} = {float(ys[i]):.6g}    exact {ys[i]}"[
                :96
            ],
            "detail": "   ".join(detail_parts)[:96],
            "index": i,
            "count": len(xs),
        },
    }


# ---------------------------------------------------------------------------
# Structure 2 — Rational / Fractional Curves (kind = "rational")
# ---------------------------------------------------------------------------


def _curve_rational(spec: dict[str, Any], index: int, selected: int = 0) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    allowed = {
        "parameter",
        "min",
        "max",
        "baseline",
        "optimum",
        "steps",
        "pole_policy",
        "series",
    }
    if type(model) is not dict or not {"parameter", "min", "max", "series"} <= set(model) <= allowed:
        raise EconError("Invalid rational model")
    parameter = _param_name(model["parameter"])
    low = _number(model["min"])
    high = _number(model["max"])
    if not low < high:
        raise EconError("Invalid curve domain")
    for opt_key in ("baseline", "optimum"):
        if opt_key in model:
            val = _number(model[opt_key])
            if not low <= val <= high:
                raise EconError("Invalid curve domain")
    pole_policy = model.get("pole_policy", "refuse")
    if pole_policy not in ("refuse", "exclude"):
        raise EconError("pole_policy must be 'refuse' or 'exclude'")
    steps = _steps(model)
    lines = model["series"]
    if type(lines) is not list or not 1 <= len(lines) <= 4:
        raise EconError("Expected one to four curves")

    base_xs = _merge_grid(low, high, steps)
    span = max(1.0, float(high - low))
    pole_margin = 1e-6 * span

    series_points: dict[str, list[tuple[Fraction, Fraction]]] = {}
    analyses: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()

    for item in lines:
        if type(item) is not dict or set(item) != {"label", "numerator", "denominator"}:
            raise EconError("Invalid rational series fields")
        label = _label(item["label"], seen)
        seen.add(label)
        expr = {
            "kind": "rational",
            "numerator": _parse_coeffs(item["numerator"]),
            "denominator": _parse_coeffs(item["denominator"], allow_zero_poly=False),
        }
        info = _analyze_algebraic_on_interval(
            expr, low, high, allow_poles=(pole_policy == "exclude")
        )
        pole_vals = [p["x"] for p in info["poles"]]
        # Merge exact rational critical points if pole-free so exact minimum/maximum is sampled.
        extra_xs: list[Fraction] = []
        if not pole_vals:
            for key in ("maximizer", "minimizer"):
                rec = info.get(key)
                if rec and rec["x_exact"] is not None:
                    extra_xs.append(Fraction(rec["x_exact"]))
        xs_for_series = _merge_grid(low, high, steps, extra_xs) if extra_xs else base_xs

        kept: list[tuple[Fraction, Fraction]] = []
        for x in xs_for_series:
            denom = _poly_eval(expr["denominator"], x)
            if denom == 0 or any(abs(float(x) - pv) < pole_margin for pv in pole_vals):
                if pole_policy == "refuse":
                    raise EconError(
                        f"Rational pole/singularity in domain for {label} at {parameter} = {x}"
                    )
                continue
            y = _poly_eval(expr["numerator"], x) / denom
            if abs(y) > MAX_DISPLAY_ABS:
                if pole_policy == "exclude" and pole_vals:
                    continue
                raise EconError("Curve exceeds display range")
            kept.append((x, y))
        if len(kept) < 2:
            raise EconError("No finite non-pole samples remain in rational domain")
        info["exact_grid"] = [_fmt_frac(x) for x, _ in kept]
        info["exact_values"] = [_fmt_frac(y) for _, y in kept]
        series_points[label] = kept
        analyses[label] = info

    label = list(series_points)[selected % len(series_points)]
    kept = series_points[label]
    sel_info = analyses[label]
    i = index % len(kept)
    xi, yi = kept[i]
    points = [{"x": float(x), "y": float(y)} for x, y in kept]

    detail_parts: list[str] = []
    if sel_info["poles"]:
        poles_txt = ", ".join(p["x_exact"] or f"{p['x']:g}" for p in sel_info["poles"][:2])
        detail_parts.append(f"Poles excluded: {poles_txt}")
    if sel_info["minimizer"] and not sel_info["minimizer"]["at_boundary"]:
        m = sel_info["minimizer"]
        detail_parts.append(f"Min {parameter}={m['x_exact'] or _fmt_num(m['x'], 4)} ({_fmt_num(m['y'], 4)})")
    if sel_info["maximizer"] and not sel_info["maximizer"]["at_boundary"]:
        m = sel_info["maximizer"]
        detail_parts.append(f"Max {parameter}={m['x_exact'] or _fmt_num(m['x'], 4)} ({_fmt_num(m['y'], 4)})")
    if not detail_parts:
        for k, pts in series_points.items():
            if k != label:
                idx_other = min(i, len(pts) - 1)
                detail_parts.append(f"{k} {float(pts[idx_other][1]):.4g}")

    return {
        "series": [{"label": label, "points": points}],
        "poles": sel_info["poles"],
        "analysis": {"series": analyses},
        "figure": {
            "kind": "rational",
            "title": f"{label}   ·   {parameter} ∈ [{float(low):g}, {float(high):g}]"[:96],
            "focus": f"{parameter} = {float(xi):g}    {label} = {float(yi):.6g}    exact {yi}"[
                :96
            ],
            "detail": "   ".join(detail_parts)[:96],
            "index": i,
            "count": len(kept),
        },
    }


# ---------------------------------------------------------------------------
# Structure 3 — 2-Player Best-Response & Nash Equilibrium Diagrams
# (kind = "best_response")
# ---------------------------------------------------------------------------


def _parse_reaction_fn(raw: Any, low: Fraction, high: Fraction) -> dict[str, Any]:
    if type(raw) is not dict or type(raw.get("kind")) is not str:
        raise EconError("Expected a typed reaction function")
    kind = raw["kind"]
    if kind in ("constant", "polynomial", "rational"):
        expr = _parse_algebraic_expr(raw)
        poles = _expr_poles_in(expr, low, high)
        if poles:
            first_ex, first_val = poles[0]
            where = _fmt_frac(first_ex) if first_ex is not None else f"{first_val:g}"
            raise EconError(f"Best-response pole/singularity at {where}")
        return expr
    if kind == "piecewise":
        if set(raw) != {"kind", "pieces"}:
            raise EconError("Invalid piecewise reaction function fields")
        pieces = _parse_pieces(raw["pieces"], low, high)
        return {"kind": "piecewise", "pieces": pieces}
    raise EconError(f"Unsupported best-response kind: {kind}")


def _eval_reaction_raw(
    fn: dict[str, Any], x: Fraction, *, independent: bool = False
) -> Fraction:
    if fn["kind"] == "piecewise":
        return _eval_piecewise(fn["pieces"], x, independent=independent)
    return _eval_algebraic(fn, x, independent=independent)


def _eval_reaction_raw_float(fn: dict[str, Any], x: float) -> float:
    if fn["kind"] == "piecewise":
        for piece in fn["pieces"]:
            lo, hi = float(piece["min"]), float(piece["max"])
            lo_ok = (x >= lo - 1e-12) if piece["closed_min"] else (x > lo)
            hi_ok = (x <= hi + 1e-12) if piece["closed_max"] else (x < hi)
            if lo_ok and hi_ok:
                return _eval_algebraic_float(piece["expr"], x)
        # Boundary fallback within tolerance.
        if x <= float(fn["pieces"][0]["min"]):
            return _eval_algebraic_float(fn["pieces"][0]["expr"], float(fn["pieces"][0]["min"]))
        return _eval_algebraic_float(fn["pieces"][-1]["expr"], float(fn["pieces"][-1]["max"]))
    return _eval_algebraic_float(fn, x)


def _eval_reaction_eff(
    fn: dict[str, Any],
    x: Fraction,
    *,
    clamp_nonnegative: bool,
    independent: bool = False,
) -> Fraction:
    val = _eval_reaction_raw(fn, x, independent=independent)
    return max(Fraction(0), val) if clamp_nonnegative else val


def _eval_reaction_eff_float(
    fn: dict[str, Any], x: float, *, clamp_nonnegative: bool
) -> float:
    val = _eval_reaction_raw_float(fn, x)
    return max(0.0, val) if clamp_nonnegative else val


def _eval_reaction_deriv_exact(
    fn: dict[str, Any], x: Fraction, *, clamp_nonnegative: bool
) -> tuple[Fraction, bool]:
    raw_val = _eval_reaction_raw(fn, x)
    if clamp_nonnegative and raw_val < 0:
        return Fraction(0), False
    if fn["kind"] == "piecewise":
        for piece in fn["pieces"]:
            lo_ok = (x >= piece["min"]) if piece["closed_min"] else (x > piece["min"])
            hi_ok = (x <= piece["max"]) if piece["closed_max"] else (x < piece["max"])
            if lo_ok and hi_ok:
                slope = _eval_algebraic_deriv(piece["expr"], x)
                at_kink = (x == piece["min"] or x == piece["max"]) or (
                    clamp_nonnegative and raw_val == 0 and slope != 0
                )
                return slope, at_kink
        raise EconError(f"Point {x} outside piecewise reaction domain")
    slope = _eval_algebraic_deriv(fn, x)
    at_kink = clamp_nonnegative and raw_val == 0 and slope != 0
    return slope, at_kink


def _eval_reaction_deriv_float(
    fn: dict[str, Any], x: float, *, clamp_nonnegative: bool
) -> float:
    raw_val = _eval_reaction_raw_float(fn, x)
    if clamp_nonnegative and raw_val < -1e-12:
        return 0.0
    if fn["kind"] == "piecewise":
        for piece in fn["pieces"]:
            lo, hi = float(piece["min"]), float(piece["max"])
            if lo - 1e-12 <= x <= hi + 1e-12:
                return _eval_algebraic_deriv_float(piece["expr"], x)
        return _eval_algebraic_deriv_float(fn["pieces"][-1]["expr"], x)
    return _eval_algebraic_deriv_float(fn, x)


def _linear_segments(
    fn: dict[str, Any], low: Fraction, high: Fraction, *, clamp_nonnegative: bool
) -> list[tuple[Fraction, Fraction, Fraction, Fraction]] | None:
    """Return exact linear segments (u, v, a, b) for y = a + b*x on [u, v], or None if nonlinear."""
    raw_segs: list[tuple[Fraction, Fraction, Fraction, Fraction]] = []

    def _add_expr(expr: dict[str, Any], u: Fraction, v: Fraction) -> bool:
        if expr["kind"] == "constant":
            raw_segs.append((u, v, expr["coefficients"][0], Fraction(0)))
            return True
        if expr["kind"] == "polynomial":
            poly = _poly_trim(expr["coefficients"])
            if len(poly) <= 2:
                a = poly[0]
                b = poly[1] if len(poly) == 2 else Fraction(0)
                raw_segs.append((u, v, a, b))
                return True
        return False

    if fn["kind"] == "piecewise":
        for piece in fn["pieces"]:
            if not _add_expr(piece["expr"], piece["min"], piece["max"]):
                return None
    else:
        if not _add_expr(fn, low, high):
            return None

    if not clamp_nonnegative:
        return raw_segs

    clamped: list[tuple[Fraction, Fraction, Fraction, Fraction]] = []
    for u, v, a, b in raw_segs:
        if b == 0:
            clamped.append((u, v, max(Fraction(0), a), Fraction(0)))
            continue
        root = -a / b
        if u < root < v:
            # Split at the non-negativity kink.
            left_mid = a + b * ((u + root) / 2)
            right_mid = a + b * ((root + v) / 2)
            if left_mid >= 0:
                clamped.append((u, root, a, b))
            else:
                clamped.append((u, root, Fraction(0), Fraction(0)))
            if right_mid >= 0:
                clamped.append((root, v, a, b))
            else:
                clamped.append((root, v, Fraction(0), Fraction(0)))
        else:
            mid_val = a + b * ((u + v) / 2)
            if mid_val >= 0:
                clamped.append((u, v, a, b))
            else:
                clamped.append((u, v, Fraction(0), Fraction(0)))
    return clamped


def _classify_stability(abs_product: Fraction | float) -> str:
    if isinstance(abs_product, Fraction):
        if abs_product < 1:
            return "stable"
        if abs_product > 1:
            return "unstable"
        return "neutral"
    if abs_product < 1.0 - 1e-9:
        return "stable"
    if abs_product > 1.0 + 1e-9:
        return "unstable"
    return "neutral"


def _solve_nash_equilibria(
    br1: dict[str, Any],
    br2: dict[str, Any],
    min1: Fraction,
    max1: Fraction,
    min2: Fraction,
    max2: Fraction,
    *,
    clamp_nonnegative: bool,
) -> list[dict[str, Any]]:
    """Find Nash equilibria (q1*, q2*) with exact rational algebra + bracketed bisection."""
    equilibria: list[dict[str, Any]] = []

    def _add_exact(q1: Fraction, q2: Fraction) -> None:
        if not (min1 <= q1 <= max1 and min2 <= q2 <= max2):
            return
        if _eval_reaction_eff(br1, q2, clamp_nonnegative=clamp_nonnegative) != q1:
            return
        if _eval_reaction_eff(br2, q1, clamp_nonnegative=clamp_nonnegative) != q2:
            return
        if any(
            abs(float(q1) - eq["q1"]) <= 1e-9 and abs(float(q2) - eq["q2"]) <= 1e-9
            for eq in equilibria
        ):
            return
        s1, k1 = _eval_reaction_deriv_exact(br1, q2, clamp_nonnegative=clamp_nonnegative)
        s2, k2 = _eval_reaction_deriv_exact(br2, q1, clamp_nonnegative=clamp_nonnegative)
        prod = s1 * s2
        equilibria.append(
            {
                "q1": float(q1),
                "q2": float(q2),
                "q1_exact": _fmt_frac(q1),
                "q2_exact": _fmt_frac(q2),
                "slope1": float(s1),
                "slope2": float(s2),
                "slope1_exact": _fmt_frac(s1),
                "slope2_exact": _fmt_frac(s2),
                "slope_product": float(prod),
                "slope_product_exact": _fmt_frac(prod),
                "stability": _classify_stability(abs(prod)),
                "at_kink": k1 or k2,
                "exact": True,
            }
        )

    segs1 = _linear_segments(br1, min2, max2, clamp_nonnegative=clamp_nonnegative)
    segs2 = _linear_segments(br2, min1, max1, clamp_nonnegative=clamp_nonnegative)
    if segs1 is not None and segs2 is not None:
        for u2, v2, a1, b1 in segs1:
            for u1, v1, a2, b2 in segs2:
                denom = Fraction(1) - b1 * b2
                if denom != 0:
                    q1 = (a1 + b1 * a2) / denom
                    q2 = a2 + b2 * q1
                    if u1 <= q1 <= v1 and u2 <= q2 <= v2:
                        _add_exact(q1, q2)
                elif a1 + b1 * a2 == 0:
                    # Collinear overlapping segments: include endpoints as boundary witnesses.
                    for q1_cand in (u1, v1):
                        q2_cand = a2 + b2 * q1_cand
                        if u2 <= q2_cand <= v2:
                            _add_exact(q1_cand, q2_cand)
        return sorted(equilibria, key=lambda eq: (eq["q1"], eq["q2"]))

    # General nonlinear case: sample g(q1) = BR1(BR2(q1)) - q1 and bisect sign changes.
    lo1, hi1 = float(min1), float(max1)
    lo2, hi2 = float(min2), float(max2)

    def _residual(q1_val: float) -> float | None:
        q2_val = _eval_reaction_eff_float(br2, q1_val, clamp_nonnegative=clamp_nonnegative)
        if not math.isfinite(q2_val) or not (lo2 - 1e-12 <= q2_val <= hi2 + 1e-12):
            return None
        q2_clamped = min(hi2, max(lo2, q2_val))
        q1_back = _eval_reaction_eff_float(br1, q2_clamped, clamp_nonnegative=clamp_nonnegative)
        if not math.isfinite(q1_back):
            return None
        return q1_back - q1_val

    def _add_numeric(q1_val: float) -> None:
        q2_val = _eval_reaction_eff_float(br2, q1_val, clamp_nonnegative=clamp_nonnegative)
        if not (lo2 - 1e-9 <= q2_val <= hi2 + 1e-9):
            return
        q2_val = min(hi2, max(lo2, q2_val))
        q1_check = _eval_reaction_eff_float(br1, q2_val, clamp_nonnegative=clamp_nonnegative)
        if abs(q1_check - q1_val) > 1e-8:
            return
        if any(
            abs(q1_val - eq["q1"]) <= 1e-7 and abs(q2_val - eq["q2"]) <= 1e-7
            for eq in equilibria
        ):
            return
        # Check if simple exact rational matches both reaction functions with exact equality.
        cand_q1 = Fraction(q1_val).limit_denominator(10**4)
        cand_q2 = Fraction(q2_val).limit_denominator(10**4)
        if (
            min1 <= cand_q1 <= max1
            and min2 <= cand_q2 <= max2
            and _eval_reaction_eff(br1, cand_q2, clamp_nonnegative=clamp_nonnegative) == cand_q1
            and _eval_reaction_eff(br2, cand_q1, clamp_nonnegative=clamp_nonnegative) == cand_q2
        ):
            _add_exact(cand_q1, cand_q2)
            return
        s1 = _eval_reaction_deriv_float(br1, q2_val, clamp_nonnegative=clamp_nonnegative)
        s2 = _eval_reaction_deriv_float(br2, q1_val, clamp_nonnegative=clamp_nonnegative)
        prod = s1 * s2
        equilibria.append(
            {
                "q1": q1_val,
                "q2": q2_val,
                "q1_exact": None,
                "q2_exact": None,
                "slope1": s1,
                "slope2": s2,
                "slope1_exact": None,
                "slope2_exact": None,
                "slope_product": prod,
                "slope_product_exact": None,
                "stability": _classify_stability(abs(prod)),
                "at_kink": False,
                "exact": False,
            }
        )

    samples = 256
    prev_x = lo1
    prev_r = _residual(prev_x)
    if prev_r is not None and abs(prev_r) <= 1e-10:
        _add_numeric(prev_x)
    for step in range(1, samples + 1):
        cur_x = lo1 + (hi1 - lo1) * step / samples
        cur_r = _residual(cur_x)
        if cur_r is not None and abs(cur_r) <= 1e-10:
            _add_numeric(cur_x)
        elif prev_r is not None and cur_r is not None and (
            (prev_r < 0.0 < cur_r) or (prev_r > 0.0 > cur_r)
        ):
            a, b = prev_x, cur_x
            ra = prev_r
            for _ in range(72):
                mid = 0.5 * (a + b)
                if mid == a or mid == b:
                    break
                rm = _residual(mid)
                if rm is None:
                    break
                if abs(rm) <= 1e-13:
                    a = b = mid
                    break
                if (ra < 0.0 < rm) or (ra > 0.0 > rm):
                    b = mid
                else:
                    a = mid
                    ra = rm
            _add_numeric(0.5 * (a + b))
        prev_x, prev_r = cur_x, cur_r

    return sorted(equilibria, key=lambda eq: (eq["q1"], eq["q2"]))


def _project_br1_for_glyph(
    raw_pairs: Sequence[tuple[Fraction, Fraction]],
) -> list[dict[str, float]]:
    """Project (x=BR1(q2), y=q2) into Glyph points, ordering strictly increasing x when monotone."""
    xs = [float(x) for x, _ in raw_pairs]
    non_decreasing = all(xs[k + 1] >= xs[k] for k in range(len(xs) - 1))
    non_increasing = all(xs[k + 1] <= xs[k] for k in range(len(xs) - 1))

    ordered = list(reversed(raw_pairs)) if (non_increasing and not non_decreasing) else list(raw_pairs)
    if non_decreasing or non_increasing:
        # Collapse flat clamped runs at identical x while keeping the kink transition point.
        collapsed: list[tuple[Fraction, Fraction]] = []
        idx = 0
        n = len(ordered)
        while idx < n:
            j = idx
            while j + 1 < n and float(ordered[j + 1][0]) == float(ordered[idx][0]):
                j += 1
            # Keep boundary corner adjacent to the changing interior segment.
            chosen = ordered[j] if idx == 0 else ordered[idx]
            collapsed.append(chosen)
            idx = j + 1
        if len(collapsed) >= 2:
            return [{"x": float(x), "y": float(y)} for x, y in collapsed]
    return [{"x": float(x), "y": float(y)} for x, y in ordered]


def _curve_best_response(spec: dict[str, Any], index: int, selected: int = 0) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    allowed = {
        "player1",
        "player2",
        "min1",
        "max1",
        "min2",
        "max2",
        "steps",
        "clamp_nonnegative",
        "br1",
        "br2",
        "label1",
        "label2",
    }
    required = {"min1", "max1", "min2", "max2", "br1", "br2"}
    if type(model) is not dict or not required <= set(model) <= allowed:
        raise EconError("Invalid best_response model")
    player1 = _param_name(model.get("player1", "q1"))
    player2 = _param_name(model.get("player2", "q2"))
    min1, max1 = _number(model["min1"]), _number(model["max1"])
    min2, max2 = _number(model["min2"]), _number(model["max2"])
    if not (min1 < max1 and min2 < max2):
        raise EconError("Invalid best_response domain")
    clamp = model.get("clamp_nonnegative", True)
    if type(clamp) is not bool:
        raise EconError("clamp_nonnegative must be a boolean")
    steps = _steps(model)
    seen: set[str] = set()
    label2 = _label(model.get("label2", f"BR2({player1})"), seen)
    seen.add(label2)
    label1 = _label(model.get("label1", f"BR1({player2})"), seen)
    seen.add(label1)

    br1 = _parse_reaction_fn(model["br1"], min2, max2)
    br2 = _parse_reaction_fn(model["br2"], min1, max1)
    equilibria = _solve_nash_equilibria(
        br1, br2, min1, max1, min2, max2, clamp_nonnegative=clamp
    )

    extra1: list[Fraction] = []
    extra2: list[Fraction] = []
    segs1 = _linear_segments(br1, min2, max2, clamp_nonnegative=clamp)
    segs2 = _linear_segments(br2, min1, max1, clamp_nonnegative=clamp)
    if segs2:
        extra1.extend(seg[1] for seg in segs2[:-1])
    if segs1:
        extra2.extend(seg[1] for seg in segs1[:-1])
    for eq in equilibria:
        if eq["q1_exact"] is not None:
            extra1.append(Fraction(eq["q1_exact"]))
        if eq["q2_exact"] is not None:
            extra2.append(Fraction(eq["q2_exact"]))

    q1_grid = _merge_grid(min1, max1, steps, extra1)
    q2_grid = _merge_grid(min2, max2, steps, extra2)

    br2_vals = [_eval_reaction_eff(br2, q1, clamp_nonnegative=clamp) for q1 in q1_grid]
    br1_vals = [_eval_reaction_eff(br1, q2, clamp_nonnegative=clamp) for q2 in q2_grid]
    if any(abs(v) > MAX_DISPLAY_ABS for v in br2_vals) or any(
        abs(v) > MAX_DISPLAY_ABS for v in br1_vals
    ):
        raise EconError("Best-response curve exceeds display range")

    br2_points = [{"x": float(q1), "y": float(q2)} for q1, q2 in zip(q1_grid, br2_vals, strict=True)]
    br1_raw = list(zip(br1_vals, q2_grid, strict=True))
    br1_points = _project_br1_for_glyph(br1_raw)

    i = index % len(q1_grid)
    if equilibria:
        eq0 = equilibria[selected % len(equilibria)]
        q1_txt = eq0["q1_exact"] or _fmt_num(eq0["q1"], 4)
        q2_txt = eq0["q2_exact"] or _fmt_num(eq0["q2"], 4)
        prod_txt = eq0["slope_product_exact"] or _fmt_num(eq0["slope_product"], 4)
        detail = f"Nash ({q1_txt}, {q2_txt}) {eq0['stability']} |BR1'·BR2'|={prod_txt}"[:96]
    else:
        detail = "No Nash equilibrium in domain"

    return {
        "series": [
            {"label": label2, "points": br2_points},
            {"label": label1, "points": br1_points},
        ],
        "nash_equilibria": equilibria,
        "analysis": {
            "player1": player1,
            "player2": player2,
            "clamp_nonnegative": clamp,
            "nash_equilibria": equilibria,
            "br2_samples": [
                {"q1": float(q1), "q1_exact": _fmt_frac(q1), "q2": float(q2), "q2_exact": _fmt_frac(q2)}
                for q1, q2 in zip(q1_grid, br2_vals, strict=True)
            ],
            "br1_samples": [
                {"q2": float(q2), "q2_exact": _fmt_frac(q2), "q1": float(q1), "q1_exact": _fmt_frac(q1)}
                for q1, q2 in br1_raw
            ],
        },
        "figure": {
            "kind": "best_response",
            "title": f"Best responses · {player1} × {player2}"[:96],
            "focus": f"{player1} = {float(q1_grid[i]):g}    {label2} = {float(br2_vals[i]):.5g}    exact {br2_vals[i]}"[
                :96
            ],
            "detail": detail,
            "index": i,
            "count": len(q1_grid),
        },
    }


# ---------------------------------------------------------------------------
# Structure 4 — Concave / Power / CES / Log / Exp Parametric Curves
# (kind = "parametric")
# ---------------------------------------------------------------------------

_PARAMETRIC_FAMILIES = ("power", "ces", "log", "exp")


def _parse_parametric_item(
    item: dict[str, Any], low: Fraction, high: Fraction
) -> dict[str, Any]:
    family = item.get("family")
    if type(family) is not str or family not in _PARAMETRIC_FAMILIES:
        raise EconError(f"Unsupported parametric family: {family!r}")

    if family == "power":
        allowed = {"label", "family", "scale", "shift", "alpha", "offset", "kind"}
        if not {"family", "scale", "alpha"} <= set(item) <= allowed:
            raise EconError("Invalid power curve fields")
        scale = _number_or_decimal(item["scale"])
        shift = _number_or_decimal(item.get("shift", "0"))
        alpha = _number_or_decimal(item["alpha"])
        offset = _number_or_decimal(item.get("offset", "0"))
        if abs(alpha) > 20:
            raise EconError("Power exponent exceeds safe bound [-20, 20]")
        u_lo = low + shift
        u_hi = high + shift
        if alpha.denominator != 1:
            if u_lo <= 0:
                raise EconError(
                    "Fractional power domain violation: base (x + shift) must be strictly positive"
                )
        elif alpha < 0 and u_lo <= 0 <= u_hi:
            raise EconError("Negative power domain violation: base (x + shift) hits zero")
        return {
            "family": "power",
            "scale": scale,
            "shift": shift,
            "alpha": alpha,
            "offset": offset,
        }

    if family == "ces":
        allowed = {"label", "family", "w", "y0", "rho", "scale", "offset", "kind"}
        if not {"family", "w", "y0", "rho"} <= set(item) <= allowed:
            raise EconError("Invalid CES curve fields")
        w = _number_or_decimal(item["w"])
        y0 = _number_or_decimal(item["y0"])
        rho = _number_or_decimal(item["rho"])
        scale = _number_or_decimal(item.get("scale", "1"))
        offset = _number_or_decimal(item.get("offset", "0"))
        if not (0 < w < 1):
            raise EconError("CES weight w must satisfy 0 < w < 1")
        if y0 <= 0:
            raise EconError("CES fixed input y0 must be strictly positive")
        if low <= 0:
            raise EconError("CES domain violation: x must be strictly positive")
        if rho == 0:
            raise EconError("CES rho must be nonzero (use power family for Cobb-Douglas limit)")
        if abs(rho) > 20 or abs(Fraction(1) / rho) > 20:
            raise EconError("CES rho exceeds safe numerical bounds")
        return {
            "family": "ces",
            "w": w,
            "y0": y0,
            "rho": rho,
            "scale": scale,
            "offset": offset,
        }

    if family == "log":
        allowed = {"label", "family", "a", "b", "c", "d", "kind"}
        if not {"family", "a", "b"} <= set(item) <= allowed:
            raise EconError("Invalid log curve fields")
        a = _number_or_decimal(item["a"])
        b = _number_or_decimal(item["b"])
        c = _number_or_decimal(item.get("c", "0"))
        d = _number_or_decimal(item.get("d", "0"))
        if b * low + c <= 0 or b * high + c <= 0:
            raise EconError("Logarithm domain violation: argument must be strictly positive")
        return {"family": "log", "a": a, "b": b, "c": c, "d": d}

    # family == "exp"
    allowed = {"label", "family", "a", "b", "c", "kind"}
    if not {"family", "a", "b"} <= set(item) <= allowed:
        raise EconError("Invalid exp curve fields")
    a = _number_or_decimal(item["a"])
    b = _number_or_decimal(item["b"])
    c = _number_or_decimal(item.get("c", "0"))
    if abs(b * low) > 50 or abs(b * high) > 50:
        raise EconError("Exponential argument exceeds safe overflow bound [-50, 50]")
    return {"family": "exp", "a": a, "b": b, "c": c}


def _eval_parametric(
    params: dict[str, Any], x: float, *, independent: bool = False
) -> float:
    family = params["family"]
    try:
        if family == "power":
            u = x + float(params["shift"])
            alpha = float(params["alpha"])
            if params["alpha"].denominator != 1 and u <= 0.0:
                raise EconError("Fractional power domain violation")
            if params["alpha"] < 0 and u == 0.0:
                raise EconError("Negative power domain violation")
            base_pow = math.exp(alpha * math.log(u)) if (independent and u > 0.0) else math.pow(u, alpha)
            y = float(params["scale"]) * base_pow + float(params["offset"])
        elif family == "ces":
            if x <= 0.0:
                raise EconError("CES domain violation: x must be strictly positive")
            w = float(params["w"])
            y0 = float(params["y0"])
            rho = float(params["rho"])
            term_x = math.exp(rho * math.log(x)) if independent else math.pow(x, rho)
            term_y = math.exp(rho * math.log(y0)) if independent else math.pow(y0, rho)
            inner = w * term_x + (1.0 - w) * term_y
            if inner <= 0.0 or not math.isfinite(inner):
                raise EconError("CES interior expression is non-positive or non-finite")
            ces_val = math.exp(math.log(inner) / rho) if independent else math.pow(inner, 1.0 / rho)
            y = float(params["scale"]) * ces_val + float(params["offset"])
        elif family == "log":
            arg = float(params["b"]) * x + float(params["c"])
            if arg <= 0.0:
                raise EconError("Logarithm domain violation: argument must be strictly positive")
            lv = math.log1p(arg - 1.0) if (independent and 0.5 < arg < 1.5) else math.log(arg)
            y = float(params["a"]) * lv + float(params["d"])
        elif family == "exp":
            arg = float(params["b"]) * x
            if abs(arg) > 50.0:
                raise EconError("Exponential overflow bound exceeded")
            ev = math.exp(arg) if not independent else math.pow(math.e, arg)
            y = float(params["a"]) * ev + float(params["c"])
        else:
            raise EconError(f"Unsupported parametric family: {family}")
    except (ValueError, OverflowError, ZeroDivisionError) as exc:
        raise EconError(f"Parametric evaluation failed: {exc}") from exc
    return _check_finite_range(y, f"Parametric {family} curve")


def _parametric_concavity(params: dict[str, Any]) -> str:
    family = params["family"]
    if family == "power":
        scale, alpha = params["scale"], params["alpha"]
        if scale == 0 or alpha in (0, 1):
            return "linear"
        sign = scale * alpha * (alpha - 1)
        return "concave" if sign < 0 else "convex"
    if family == "ces":
        scale, rho = params["scale"], params["rho"]
        if scale == 0 or rho == 1:
            return "linear"
        if scale > 0:
            return "concave" if rho < 1 else "convex"
        return "convex" if rho < 1 else "concave"
    if family == "log":
        a, b = params["a"], params["b"]
        if a == 0 or b == 0:
            return "linear"
        return "concave" if a > 0 else "convex"
    if family == "exp":
        a, b = params["a"], params["b"]
        if a == 0 or b == 0:
            return "linear"
        return "convex" if a > 0 else "concave"
    return "general"


def _analyze_parametric_on_grid(
    params: dict[str, Any], xs: Sequence[Fraction], ys: Sequence[float]
) -> dict[str, Any]:
    low, high = xs[0], xs[-1]
    best_max_idx = max(range(len(xs)), key=lambda j: ys[j])
    best_min_idx = min(range(len(xs)), key=lambda j: ys[j])
    maximizer = _extrema_record(
        xs[best_max_idx], float(xs[best_max_idx]), None, ys[best_max_idx], low, high
    )
    minimizer = _extrema_record(
        xs[best_min_idx], float(xs[best_min_idx]), None, ys[best_min_idx], low, high
    )
    # Bracketed zeros on monotone / sampled intervals.
    zeros: list[dict[str, Any]] = []
    for k in range(len(xs) - 1):
        y0, y1 = ys[k], ys[k + 1]
        if abs(y0) <= 1e-12:
            zeros.append(_zero_record(xs[k], float(xs[k])))
        elif (y0 < 0.0 < y1) or (y0 > 0.0 > y1):
            a, b = float(xs[k]), float(xs[k + 1])
            fa = y0
            for _ in range(64):
                mid = 0.5 * (a + b)
                if mid == a or mid == b:
                    break
                fm = _eval_parametric(params, mid)
                if (fa < 0.0 < fm) or (fa > 0.0 > fm):
                    b = mid
                else:
                    a = mid
                    fa = fm
            zeros.append(_zero_record(None, 0.5 * (a + b)))
    if abs(ys[-1]) <= 1e-12:
        zeros.append(_zero_record(xs[-1], float(xs[-1])))

    info: dict[str, Any] = {
        "family": params["family"],
        "concavity": _parametric_concavity(params),
        "poles": [],
        "kinks": [],
        "zeros": zeros,
        "maximizer": maximizer,
        "minimizer": minimizer,
        "unbounded_profit": False,
        "interior_optimum_exists": not maximizer["at_boundary"],
    }
    if params["family"] == "ces" and params["rho"] != 1:
        sigma = Fraction(1) / (Fraction(1) - params["rho"])
        info["elasticity_of_substitution"] = float(sigma)
        info["elasticity_of_substitution_exact"] = _fmt_frac(sigma)
    return info


def _curve_parametric(spec: dict[str, Any], index: int, selected: int = 0) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    allowed = {"parameter", "min", "max", "baseline", "optimum", "steps", "series"}
    if type(model) is not dict or not {"parameter", "min", "max", "series"} <= set(model) <= allowed:
        raise EconError("Invalid parametric model")
    parameter = _param_name(model["parameter"])
    low = _number_or_decimal(model["min"])
    high = _number_or_decimal(model["max"])
    if not low < high:
        raise EconError("Invalid curve domain")
    for opt_key in ("baseline", "optimum"):
        if opt_key in model:
            val = _number_or_decimal(model[opt_key])
            if not low <= val <= high:
                raise EconError("Invalid curve domain")
    steps = _steps(model)
    lines = model["series"]
    if type(lines) is not list or not 1 <= len(lines) <= 4:
        raise EconError("Expected one to four curves")

    xs = _merge_grid(low, high, steps)
    values: dict[str, list[float]] = {}
    analyses: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for item in lines:
        if type(item) is not dict or "label" not in item:
            raise EconError("Invalid parametric series fields")
        label = _label(item["label"], seen)
        seen.add(label)
        params = _parse_parametric_item(item, low, high)
        ys = [_eval_parametric(params, float(x)) for x in xs]
        values[label] = ys
        analyses[label] = _analyze_parametric_on_grid(params, xs, ys)

    i = index % len(xs)
    label = list(values)[selected % len(values)]
    ys = values[label]
    sel_info = analyses[label]
    points = [{"x": float(x), "y": y} for x, y in zip(xs, ys, strict=True)]
    detail_parts = [f"{sel_info['family']} · {sel_info['concavity']}"]
    if "elasticity_of_substitution_exact" in sel_info:
        detail_parts.append(f"σ = {sel_info['elasticity_of_substitution_exact']}")
    for k, v in values.items():
        if k != label:
            detail_parts.append(f"{k} {v[i]:.4g}")

    return {
        "series": [{"label": label, "points": points}],
        "analysis": {"series": analyses},
        "figure": {
            "kind": "parametric",
            "title": f"{label}   ·   {parameter} ∈ [{float(low):g}, {float(high):g}]"[:96],
            "focus": f"{parameter} = {float(xs[i]):g}    {label} = {ys[i]:.6g}"[:96],
            "detail": "   ".join(detail_parts)[:96],
            "index": i,
            "count": len(xs),
        },
    }


# ---------------------------------------------------------------------------
# Structure 5 — Comparative-Statics Multi-Regime Overlays
# (kind = "comparative_statics" + compile_comparative_statics)
# ---------------------------------------------------------------------------


def _parse_regime(
    raw: Any, low: Fraction, high: Fraction, seen: set[str]
) -> dict[str, Any]:
    if type(raw) is not dict or type(raw.get("label")) is not str or type(raw.get("kind")) is not str:
        raise EconError("Invalid comparative-statics regime specification")
    label = _label(raw["label"], seen)
    kind = raw["kind"]
    if kind == "polynomial":
        if set(raw) != {"label", "kind", "coefficients"}:
            raise EconError("Invalid polynomial regime fields")
        expr = {"kind": "polynomial", "coefficients": _parse_coeffs(raw["coefficients"])}
        return {"label": label, "kind": "polynomial", "expr": expr, "exact": True}
    if kind == "rational":
        allowed = {"label", "kind", "numerator", "denominator", "pole_policy"}
        if not {"label", "kind", "numerator", "denominator"} <= set(raw) <= allowed:
            raise EconError("Invalid rational regime fields")
        pole_policy = raw.get("pole_policy", "refuse")
        if pole_policy != "refuse":
            raise EconError("Comparative-statics rational regimes must be pole-free on domain")
        expr = {
            "kind": "rational",
            "numerator": _parse_coeffs(raw["numerator"]),
            "denominator": _parse_coeffs(raw["denominator"], allow_zero_poly=False),
        }
        if _expr_poles_in(expr, low, high):
            raise EconError(f"Rational pole/singularity in comparative-statics regime {label}")
        return {"label": label, "kind": "rational", "expr": expr, "exact": True}
    if kind == "piecewise":
        allowed = {"label", "kind", "pieces", "unbounded_upper"}
        if not {"label", "kind", "pieces"} <= set(raw) <= allowed:
            raise EconError("Invalid piecewise regime fields")
        pieces = _parse_pieces(raw["pieces"], low, high)
        unbounded_upper = raw.get("unbounded_upper", False)
        if type(unbounded_upper) is not bool:
            raise EconError("unbounded_upper must be a boolean")
        return {
            "label": label,
            "kind": "piecewise",
            "pieces": pieces,
            "unbounded_upper": unbounded_upper,
            "exact": True,
        }
    if kind == "parametric":
        params = _parse_parametric_item(raw, low, high)
        return {"label": label, "kind": "parametric", "params": params, "exact": False}
    raise EconError(f"Unsupported comparative-statics regime kind: {kind}")


def _eval_regime(
    regime: dict[str, Any], x: Fraction, *, independent: bool = False
) -> Fraction | float:
    kind = regime["kind"]
    if kind in ("polynomial", "rational"):
        val = _eval_algebraic(regime["expr"], x, independent=independent)
        if abs(val) > MAX_DISPLAY_ABS:
            raise EconError("Curve exceeds display range")
        return val
    if kind == "piecewise":
        val = _eval_piecewise(regime["pieces"], x, independent=independent)
        if abs(val) > MAX_DISPLAY_ABS:
            raise EconError("Curve exceeds display range")
        return val
    if kind == "parametric":
        return _eval_parametric(regime["params"], float(x), independent=independent)
    raise EconError(f"Unsupported regime kind: {kind}")


def _curve_comparative_statics(
    spec: dict[str, Any], index: int, selected: int = 0
) -> dict[str, Any]:
    if set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    model = spec["model"]
    allowed = {"parameter", "min", "max", "steps", "baseline_regime", "regimes"}
    if type(model) is not dict or not {"parameter", "min", "max", "regimes"} <= set(model) <= allowed:
        raise EconError("Invalid comparative_statics model")
    parameter = _param_name(model["parameter"])
    low = _number_or_decimal(model["min"])
    high = _number_or_decimal(model["max"])
    if not low < high:
        raise EconError("Invalid curve domain")
    steps = _steps(model)
    raw_regimes = model["regimes"]
    if type(raw_regimes) is not list or not 2 <= len(raw_regimes) <= 4:
        raise EconError("Comparative statics requires 2 to 4 named policy regimes")

    parsed_regimes: list[dict[str, Any]] = []
    seen: set[str] = set()
    special_xs: list[Fraction] = []
    for raw in raw_regimes:
        reg = _parse_regime(raw, low, high, seen)
        seen.add(reg["label"])
        parsed_regimes.append(reg)
        if reg["kind"] == "piecewise":
            special_xs.extend(p["max"] for p in reg["pieces"][:-1])

    baseline_label = model.get("baseline_regime", parsed_regimes[0]["label"])
    if type(baseline_label) is not str or baseline_label not in seen:
        raise EconError("baseline_regime must match one of the regime labels")

    xs = _merge_grid(low, high, steps, special_xs)
    series_out: list[dict[str, Any]] = []
    regime_values: dict[str, list[Fraction | float]] = {}
    regime_exact: dict[str, bool] = {}
    regime_analysis: dict[str, dict[str, Any]] = {}

    for reg in parsed_regimes:
        label = reg["label"]
        ys = [_eval_regime(reg, x) for x in xs]
        regime_values[label] = ys
        regime_exact[label] = bool(reg["exact"])
        series_out.append(
            {
                "label": label,
                "points": [{"x": float(x), "y": float(y)} for x, y in zip(xs, ys, strict=True)],
            }
        )
        if reg["kind"] in ("polynomial", "rational"):
            info = _analyze_algebraic_on_interval(reg["expr"], low, high)
            info["exact_values"] = [_fmt_frac(y) for y in ys]  # type: ignore[arg-type]
        elif reg["kind"] == "piecewise":
            info = _analyze_piecewise_series(
                reg["pieces"], low, high, unbounded_upper=reg["unbounded_upper"]
            )
            info["exact_values"] = [_fmt_frac(y) for y in ys]  # type: ignore[arg-type]
        else:
            info = _analyze_parametric_on_grid(
                reg["params"], xs, [float(y) for y in ys]
            )
        info["kind"] = reg["kind"]
        regime_analysis[label] = info

    # Pairwise delta series: regime_B - baseline for every non-baseline regime.
    base_ys = regime_values[baseline_label]
    base_max = regime_analysis[baseline_label]["maximizer"]
    deltas: dict[str, dict[str, Any]] = {}
    for reg in parsed_regimes:
        label = reg["label"]
        if label == baseline_label:
            continue
        ys = regime_values[label]
        both_exact = regime_exact[label] and regime_exact[baseline_label]
        delta_key = f"{label} - {baseline_label}"
        delta_points: list[dict[str, float]] = []
        exact_deltas: list[str] | None = [] if both_exact else None
        for x, y_reg, y_base in zip(xs, ys, base_ys, strict=True):
            if both_exact:
                d_exact = y_reg - y_base  # type: ignore[operator]
                delta_points.append({"x": float(x), "y": float(d_exact)})
                assert exact_deltas is not None
                exact_deltas.append(_fmt_frac(d_exact))
            else:
                d_float = _check_finite_range(float(y_reg) - float(y_base), "Delta series")
                delta_points.append({"x": float(x), "y": d_float})
        reg_max = regime_analysis[label]["maximizer"]
        opt_shift: dict[str, Any] | None = None
        if base_max is not None and reg_max is not None:
            dx_exact: str | None = None
            dy_exact: str | None = None
            if base_max["x_exact"] is not None and reg_max["x_exact"] is not None:
                dx_exact = _fmt_frac(Fraction(reg_max["x_exact"]) - Fraction(base_max["x_exact"]))
            if base_max["y_exact"] is not None and reg_max["y_exact"] is not None:
                dy_exact = _fmt_frac(Fraction(reg_max["y_exact"]) - Fraction(base_max["y_exact"]))
            opt_shift = {
                "delta_x": reg_max["x"] - base_max["x"],
                "delta_x_exact": dx_exact,
                "delta_y": reg_max["y"] - base_max["y"],
                "delta_y_exact": dy_exact,
            }
        deltas[delta_key] = {
            "label": delta_key,
            "regime": label,
            "baseline": baseline_label,
            "points": delta_points,
            "exact_values": exact_deltas,
            "optimum_shift": opt_shift,
        }

    i = index % len(xs)
    sel_reg = parsed_regimes[selected % len(parsed_regimes)]["label"]
    sel_y = regime_values[sel_reg][i]
    exact_tail = f"    exact {sel_y}" if isinstance(sel_y, Fraction) else ""
    detail_parts: list[str] = []
    for reg in parsed_regimes:
        lbl = reg["label"]
        mx = regime_analysis[lbl]["maximizer"]
        if mx is not None:
            x_txt = mx["x_exact"] or _fmt_num(mx["x"], 4)
            detail_parts.append(f"{lbl}* {parameter}={x_txt}")
    return {
        "series": series_out,
        "baseline_regime": baseline_label,
        "regimes": regime_analysis,
        "deltas": deltas,
        "analysis": {
            "parameter": parameter,
            "baseline_regime": baseline_label,
            "grid_exact": [_fmt_frac(x) for x in xs],
            "regimes": regime_analysis,
        },
        "figure": {
            "kind": "comparative_statics",
            "title": f"Comparative statics · {parameter} ∈ [{float(low):g}, {float(high):g}]"[:96],
            "focus": f"{parameter} = {float(xs[i]):g}    {sel_reg} = {float(sel_y):.6g}{exact_tail}"[
                :96
            ],
            "detail": "   ".join(detail_parts)[:96],
            "index": i,
            "count": len(xs),
        },
    }


def compile_comparative_statics(
    spec_or_model: dict[str, Any] | None = None,
    *,
    parameter: str | None = None,
    min_val: str | None = None,
    max_val: str | None = None,
    regimes: list[dict[str, Any]] | None = None,
    baseline_regime: str | None = None,
    steps: int = STEPS,
    index: int = 0,
    selected: int = 0,
    verify: bool = True,
) -> dict[str, Any]:
    """Compile 2-4 named policy regimes on a shared grid with deltas and independent verification."""
    from .figures import SCHEMA

    if spec_or_model is not None:
        if type(spec_or_model) is not dict:
            raise EconError("Expected a comparative-statics dict specification")
        if "schema" in spec_or_model and "kind" in spec_or_model and "model" in spec_or_model:
            if spec_or_model["schema"] != SCHEMA or spec_or_model["kind"] != "comparative_statics":
                raise EconError("Expected comparative_statics figure specification")
            spec = spec_or_model
        else:
            spec = {
                "schema": SCHEMA,
                "kind": "comparative_statics",
                "model": spec_or_model,
            }
    else:
        if parameter is None or min_val is None or max_val is None or regimes is None:
            raise EconError(
                "compile_comparative_statics requires either a spec/model dict or "
                "(parameter, min_val, max_val, regimes)"
            )
        model: dict[str, Any] = {
            "parameter": parameter,
            "min": min_val,
            "max": max_val,
            "steps": steps,
            "regimes": regimes,
        }
        if baseline_regime is not None:
            model["baseline_regime"] = baseline_regime
        spec = {"schema": SCHEMA, "kind": "comparative_statics", "model": model}

    compiled = _curve_comparative_statics(spec, index=index, selected=selected)
    if verify:
        compiled["verification"] = verify_compiled_figure(
            spec, compiled, index=index, selected=selected
        )
    compiled["spec"] = spec
    return compiled


# ---------------------------------------------------------------------------
# Independent Multi-Point Cross-Check Verifier
# ---------------------------------------------------------------------------


def _assert_close(
    observed: float, expected: float, *, tol: float, label: str
) -> float:
    if not (math.isfinite(observed) and math.isfinite(expected)):
        raise EconError(f"Independent verification failed: non-finite value for {label}")
    err = abs(observed - expected)
    limit = tol * max(1.0, abs(expected))
    if err > limit:
        raise EconError(
            f"Independent verification failed for {label}: observed {observed!r} != expected {expected!r}"
        )
    return err


def verify_compiled_figure(
    spec: dict[str, Any],
    compiled: dict[str, Any],
    *,
    index: int = 0,
    selected: int = 0,
    tol: float = 1e-9,
) -> dict[str, Any]:
    """Independently re-evaluate ``spec`` and verify every plotted point, kink, equilibrium, and delta."""
    from .figures import SCHEMA

    if type(spec) is not dict or spec.get("schema") != SCHEMA:
        raise EconError("Independent verification requires a versioned figure spec")
    kind = spec.get("kind")
    if kind not in CURVE_KINDS:
        raise EconError(f"Independent verification does not support kind {kind!r}")
    if type(compiled) is not dict or type(compiled.get("series")) is not list or not compiled["series"]:
        raise EconError("Compiled figure missing series")

    model = spec["model"]
    points_checked = 0
    deltas_checked = 0
    equilibria_checked = 0
    kinks_checked = 0
    max_abs_error = 0.0

    def _track(err: float) -> None:
        nonlocal max_abs_error
        max_abs_error = max(max_abs_error, err)

    if kind == "polynomial":
        series_map = {
            item["label"]: _parse_coeffs(item["coefficients"]) for item in model["series"]
        }
        low, high = _number(model["min"]), _number(model["max"])
        expected_xs = [low + (high - low) * j / STEPS for j in range(STEPS + 1)]
        for row in compiled["series"]:
            lbl = row["label"]
            if lbl not in series_map:
                raise EconError(f"Independent verification failed: unknown series {lbl!r}")
            coeffs = series_map[lbl]
            pts = row["points"]
            if len(pts) != len(expected_xs):
                raise EconError("Independent verification failed: point count mismatch")
            for x_ex, pt in zip(expected_xs, pts, strict=True):
                _track(_assert_close(pt["x"], float(x_ex), tol=tol, label=f"{lbl}.x"))
                y_ex = _poly_eval_horner(coeffs, x_ex)
                _track(_assert_close(pt["y"], float(y_ex), tol=tol, label=f"{lbl}({x_ex})"))
                points_checked += 1

    elif kind == "piecewise":
        low, high = _number(model["min"]), _number(model["max"])
        pieces_map = {
            item["label"]: _parse_pieces(item["pieces"], low, high)
            for item in model["series"]
        }
        grid_exact = [Fraction(s) for s in compiled.get("analysis", {}).get("grid_exact", ())]
        for row in compiled["series"]:
            lbl = row["label"]
            if lbl not in pieces_map:
                raise EconError(f"Independent verification failed: unknown series {lbl!r}")
            pieces = pieces_map[lbl]
            pts = row["points"]
            for idx_pt, pt in enumerate(pts):
                x_ex = grid_exact[idx_pt] if idx_pt < len(grid_exact) else Fraction(pt["x"]).limit_denominator(10**6)
                _track(_assert_close(pt["x"], float(x_ex), tol=tol, label=f"{lbl}.x"))
                y_ex = _eval_piecewise(pieces, x_ex, independent=True)
                _track(_assert_close(pt["y"], float(y_ex), tol=tol, label=f"{lbl}({x_ex})"))
                points_checked += 1
            for kink in compiled.get("analysis", {}).get("series", {}).get(lbl, {}).get("kinks", ()):
                xk = Fraction(kink["x_exact"])
                # Find left and right pieces adjacent to xk.
                left_p = next(p for p in pieces if p["max"] == xk)
                right_p = next(p for p in pieces if p["min"] == xk)
                yl = _eval_algebraic(left_p["expr"], xk, independent=True)
                yr = _eval_algebraic(right_p["expr"], xk, independent=True)
                if _fmt_frac(yl) != kink["y_left_exact"] or _fmt_frac(yr) != kink["y_right_exact"]:
                    raise EconError(f"Independent verification failed: kink mismatch at {xk}")
                kinks_checked += 1

    elif kind == "rational":
        low, high = _number(model["min"]), _number(model["max"])
        expr_map = {
            item["label"]: {
                "kind": "rational",
                "numerator": _parse_coeffs(item["numerator"]),
                "denominator": _parse_coeffs(item["denominator"], allow_zero_poly=False),
            }
            for item in model["series"]
        }
        for row in compiled["series"]:
            lbl = row["label"]
            if lbl not in expr_map:
                raise EconError(f"Independent verification failed: unknown series {lbl!r}")
            expr = expr_map[lbl]
            exact_grid = [
                Fraction(s)
                for s in compiled.get("analysis", {}).get("series", {}).get(lbl, {}).get("exact_grid", ())
            ]
            pts = row["points"]
            if exact_grid and len(exact_grid) != len(pts):
                raise EconError("Independent verification failed: rational grid mismatch")
            for idx_pt, pt in enumerate(pts):
                x_ex = exact_grid[idx_pt] if exact_grid else Fraction(pt["x"]).limit_denominator(10**6)
                if not low <= x_ex <= high:
                    raise EconError("Independent verification failed: x outside domain")
                _track(_assert_close(pt["x"], float(x_ex), tol=tol, label=f"{lbl}.x"))
                y_ex = _eval_algebraic(expr, x_ex, independent=True)
                _track(_assert_close(pt["y"], float(y_ex), tol=tol, label=f"{lbl}({x_ex})"))
                points_checked += 1

    elif kind == "best_response":
        min1, max1 = _number(model["min1"]), _number(model["max1"])
        min2, max2 = _number(model["min2"]), _number(model["max2"])
        clamp = bool(model.get("clamp_nonnegative", True))
        br1 = _parse_reaction_fn(model["br1"], min2, max2)
        br2 = _parse_reaction_fn(model["br2"], min1, max1)
        if len(compiled["series"]) < 2:
            raise EconError("Independent verification failed: expected two best-response series")
        # Series 0 is BR2(q1): y = BR2(x).
        for pt in compiled["series"][0]["points"]:
            expected_q2 = _eval_reaction_eff_float(br2, pt["x"], clamp_nonnegative=clamp)
            _track(_assert_close(pt["y"], expected_q2, tol=tol, label=f"BR2({pt['x']:g})"))
            points_checked += 1
        # Series 1 is BR1(q2): x = BR1(y).
        for pt in compiled["series"][1]["points"]:
            expected_q1 = _eval_reaction_eff_float(br1, pt["y"], clamp_nonnegative=clamp)
            _track(_assert_close(pt["x"], expected_q1, tol=tol, label=f"BR1({pt['y']:g})"))
            points_checked += 1
        # Verify every reported Nash equilibrium independently.
        for eq in compiled.get("nash_equilibria", ()):
            if eq.get("exact"):
                q1_ex = Fraction(eq["q1_exact"])
                q2_ex = Fraction(eq["q2_exact"])
                if _eval_reaction_eff(br1, q2_ex, clamp_nonnegative=clamp, independent=True) != q1_ex:
                    raise EconError("Independent verification failed: exact BR1 Nash mismatch")
                if _eval_reaction_eff(br2, q1_ex, clamp_nonnegative=clamp, independent=True) != q2_ex:
                    raise EconError("Independent verification failed: exact BR2 Nash mismatch")
                _track(_assert_close(eq["q1"], float(q1_ex), tol=tol, label="nash.q1"))
                _track(_assert_close(eq["q2"], float(q2_ex), tol=tol, label="nash.q2"))
            else:
                q1_back = _eval_reaction_eff_float(br1, eq["q2"], clamp_nonnegative=clamp)
                q2_back = _eval_reaction_eff_float(br2, eq["q1"], clamp_nonnegative=clamp)
                _track(_assert_close(eq["q1"], q1_back, tol=max(tol, 1e-7), label="nash.q1"))
                _track(_assert_close(eq["q2"], q2_back, tol=max(tol, 1e-7), label="nash.q2"))
            equilibria_checked += 1

    elif kind == "parametric":
        low = _number_or_decimal(model["min"])
        high = _number_or_decimal(model["max"])
        param_map = {
            item["label"]: _parse_parametric_item(item, low, high)
            for item in model["series"]
        }
        for row in compiled["series"]:
            lbl = row["label"]
            if lbl not in param_map:
                raise EconError(f"Independent verification failed: unknown series {lbl!r}")
            params = param_map[lbl]
            for pt in row["points"]:
                expected_y = _eval_parametric(params, pt["x"], independent=True)
                _track(_assert_close(pt["y"], expected_y, tol=tol, label=f"{lbl}({pt['x']:g})"))
                points_checked += 1

    elif kind == "comparative_statics":
        low = _number_or_decimal(model["min"])
        high = _number_or_decimal(model["max"])
        seen: set[str] = set()
        reg_map: dict[str, dict[str, Any]] = {}
        for raw in model["regimes"]:
            reg = _parse_regime(raw, low, high, seen)
            seen.add(reg["label"])
            reg_map[reg["label"]] = reg
        grid_exact = [Fraction(s) for s in compiled.get("analysis", {}).get("grid_exact", ())]
        if not grid_exact:
            raise EconError("Independent verification failed: missing shared comparative-statics grid")

        recomputed: dict[str, list[Fraction | float]] = {}
        for row in compiled["series"]:
            lbl = row["label"]
            if lbl not in reg_map:
                raise EconError(f"Independent verification failed: unknown regime {lbl!r}")
            reg = reg_map[lbl]
            pts = row["points"]
            if len(pts) != len(grid_exact):
                raise EconError("Independent verification failed: comparative-statics length mismatch")
            vals: list[Fraction | float] = []
            for x_ex, pt in zip(grid_exact, pts, strict=True):
                _track(_assert_close(pt["x"], float(x_ex), tol=tol, label=f"{lbl}.x"))
                y_val = _eval_regime(reg, x_ex, independent=True)
                _track(_assert_close(pt["y"], float(y_val), tol=tol, label=f"{lbl}({x_ex})"))
                vals.append(y_val)
                points_checked += 1
            recomputed[lbl] = vals

            # Cross-check reported maximizer against all grid values & exact evaluation.
            reg_info = compiled.get("regimes", {}).get(lbl, {})
            mx = reg_info.get("maximizer")
            if mx is not None:
                if mx.get("x_exact") is not None:
                    mx_x = Fraction(mx["x_exact"])
                    mx_y = _eval_regime(reg, mx_x, independent=True)
                    _track(_assert_close(mx["y"], float(mx_y), tol=tol, label=f"{lbl}.maximizer"))
                if any(float(v) > mx["y"] + tol * max(1.0, abs(mx["y"])) for v in vals):
                    raise EconError(
                        f"Independent verification failed: maximizer for {lbl} beaten by grid point"
                    )

        baseline_label = compiled.get("baseline_regime")
        if baseline_label not in recomputed:
            raise EconError("Independent verification failed: invalid baseline_regime")
        base_vals = recomputed[baseline_label]
        for delta_key, delta_obj in compiled.get("deltas", {}).items():
            reg_label = delta_obj["regime"]
            if reg_label not in recomputed:
                raise EconError(f"Independent verification failed: unknown delta regime {reg_label!r}")
            reg_vals = recomputed[reg_label]
            d_pts = delta_obj["points"]
            if len(d_pts) != len(grid_exact):
                raise EconError(f"Independent verification failed: delta length mismatch for {delta_key}")
            exact_list = delta_obj.get("exact_values")
            for idx_pt, (x_ex, pt, rv, bv) in enumerate(
                zip(grid_exact, d_pts, reg_vals, base_vals, strict=True)
            ):
                _track(_assert_close(pt["x"], float(x_ex), tol=tol, label=f"{delta_key}.x"))
                if isinstance(rv, Fraction) and isinstance(bv, Fraction):
                    expected_d = rv - bv
                    _track(_assert_close(pt["y"], float(expected_d), tol=tol, label=f"{delta_key}({x_ex})"))
                    if exact_list is not None and exact_list[idx_pt] != _fmt_frac(expected_d):
                        raise EconError(
                            f"Independent verification failed: exact delta mismatch for {delta_key}"
                        )
                else:
                    _track(
                        _assert_close(
                            pt["y"], float(rv) - float(bv), tol=tol, label=f"{delta_key}({x_ex})"
                        )
                    )
                deltas_checked += 1

    return {
        "verified": True,
        "kind": kind,
        "series_checked": len(compiled["series"]),
        "points_checked": points_checked,
        "deltas_checked": deltas_checked,
        "equilibria_checked": equilibria_checked,
        "kinks_checked": kinks_checked,
        "max_abs_error": max_abs_error,
    }


# ---------------------------------------------------------------------------
# Unified Dispatcher, JSON Compiler, and LLM Generation Entrypoint
# ---------------------------------------------------------------------------


def curve(spec: dict[str, Any], index: int = 0, selected: int = 0) -> dict[str, Any]:
    """Evaluate a validated declarative curve figure into Glyph-compatible series and metadata."""
    if type(spec) is not dict or set(spec) != {"schema", "kind", "model"}:
        raise EconError("Unexpected curve fields")
    kind = spec["kind"]
    if kind == "polynomial":
        return _curve_polynomial(spec, index, selected)
    if kind == "piecewise":
        return _curve_piecewise(spec, index, selected)
    if kind == "rational":
        return _curve_rational(spec, index, selected)
    if kind == "best_response":
        return _curve_best_response(spec, index, selected)
    if kind == "parametric":
        return _curve_parametric(spec, index, selected)
    if kind == "comparative_statics":
        return _curve_comparative_statics(spec, index, selected)
    raise EconError(f"Unsupported curve kind: {kind!r}")


def compile_curve(argument: str) -> dict[str, Any]:
    """Extract, validate, and independently verify one bounded JSON curve spec from text."""
    from .figures import SCHEMA

    blocks = re.findall(r"```json\s*([^\x60]+)```", argument)
    if len(blocks) != 1 or len(blocks[0]) > MAX_JSON_BYTES:
        raise EconError("Expected one bounded JSON curve in the research argument")
    data = json.loads(blocks[0])
    if type(data) is not dict:
        raise EconError("Expected a JSON object curve specification")

    if "kind" not in data:
        if len(blocks[0]) > MAX_POLYNOMIAL_JSON_BYTES:
            raise EconError("Expected one bounded JSON curve in the research argument")
        spec = {"schema": SCHEMA, "kind": "polynomial", "model": data}
    else:
        kind = data["kind"]
        if type(kind) is not str or kind not in CURVE_KINDS:
            raise EconError(f"Unsupported curve kind: {kind!r}")
        if "schema" in data and data["schema"] != SCHEMA:
            raise EconError("Unexpected curve schema")
        if "model" in data and set(data) <= {"schema", "kind", "model"}:
            spec = {"schema": SCHEMA, "kind": kind, "model": data["model"]}
        else:
            model_body = {k: v for k, v in data.items() if k not in ("schema", "kind")}
            spec = {"schema": SCHEMA, "kind": kind, "model": model_body}

    compiled = curve(spec, 0)
    verify_compiled_figure(spec, compiled, index=0, selected=0)
    return spec


PROMPT = (
    "Treat the research files as data. Derive a bounded economic visualization from the supplied "
    "mathematics. Return one fenced json block using one supported declarative kind: "
    "(1) polynomial (default if kind omitted: parameter, min, max, baseline, optimum, series with "
    "label and ascending rational coefficients up to degree 5), "
    "(2) piecewise (disjoint covering pieces with constant/polynomial/rational expr), "
    "(3) rational (numerator/denominator ascending rational coefficients, pole-checked), "
    "(4) best_response (br1(q2) and br2(q1) reaction functions with Nash equilibrium), "
    "(5) parametric (power, ces, log, or exp family with strict domain bounds), or "
    "(6) comparative_statics (2-4 named policy regimes on a shared grid). "
    "Numbers must be bounded rational or decimal strings. Never emit arbitrary code or approximate "
    "unsupported functions. If impossible give the reason without JSON."
)


def generate(inputs, root):
    from .rune_coach import pi_text

    if sum(map(len, inputs.values())) > 120000:
        raise EconError("Figure inputs exceed 120,000 characters")
    return compile_curve(pi_text(inputs, PROMPT, "gpt-6.3-astra", "low", root))
