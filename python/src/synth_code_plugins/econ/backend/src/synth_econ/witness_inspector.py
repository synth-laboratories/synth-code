"""Generic typed witness & model-mismatch risk card builder for ``Proof & Review``.

Explicitly surfaces structured witness parameters, boundary checks, a non-dismissible
``compiled_only`` banner whenever independent semantic verification has not passed,
and structured model-mismatch risk flags.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final, Literal

from .approvals import CheckStatus, CompilationStatus, VerificationLedger

__all__ = [
    "COMPILED_ONLY_BANNER",
    "BoundaryCheck",
    "ModelMismatchRisk",
    "WitnessInspectionCard",
    "WitnessParameter",
    "build_cournot_witness_card",
    "build_queue_stability_witness_card",
    "build_witness_card",
]

COMPILED_ONLY_BANNER: Final[str] = (
    "COMPILED ONLY — compilation does not imply semantic validity or human publication approval."
)
STALE_BANNER: Final[str] = (
    "STALE / INVALIDATED — target statement digest changed; re-verify before relying on this witness."
)


@dataclass(frozen=True, slots=True)
class WitnessParameter:
    """Typed parameter extracted from a formal or numerical economic witness."""

    name: str
    value: float | int | str
    unit: str = ""
    expected_range: str = ""
    status: Literal["ok", "boundary", "violation"] = "ok"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "expected_range": self.expected_range,
            "status": self.status,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class BoundaryCheck:
    """Explicit domain or boundary check evaluated on the witness."""

    name: str
    condition: str
    observed: str
    threshold: str
    passed: bool
    severity: Literal["info", "warning", "critical"] = "info"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "condition": self.condition,
            "observed": self.observed,
            "threshold": self.threshold,
            "passed": self.passed,
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class ModelMismatchRisk:
    """Structured risk flag highlighting potential drift between formal theorem and economic model."""

    risk_id: str
    category: Literal[
        "boundary_sensitivity",
        "assumption_gap",
        "definition_drift",
        "vacuous_regime",
        "discretization_mismatch",
    ]
    severity: Literal["low", "medium", "high", "critical"]
    title: str
    description: str
    assumption_violated: str = ""
    mitigation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_id": self.risk_id,
            "category": self.category,
            "severity": self.severity,
            "title": self.title,
            "description": self.description,
            "assumption_violated": self.assumption_violated,
            "mitigation": self.mitigation,
        }


@dataclass(frozen=True, slots=True)
class WitnessInspectionCard:
    """Typed witness & model-mismatch risk card rendered inside ``Proof & Review``."""

    witness_id: str
    theorem_title: str
    target_path: str
    target_sha256: str
    compilation_status: CompilationStatus
    semantic_verification_status: CheckStatus
    stale: bool
    trust_banner: str
    parameters: tuple[WitnessParameter, ...] = ()
    boundary_checks: tuple[BoundaryCheck, ...] = ()
    mismatch_risks: tuple[ModelMismatchRisk, ...] = ()

    @property
    def has_blocking_risks(self) -> bool:
        return any(risk.severity in ("high", "critical") for risk in self.mismatch_risks) or any(
            not check.passed and check.severity == "critical" for check in self.boundary_checks
        )

    @property
    def trust_badge(self) -> str:
        if self.stale:
            return "STALE"
        if self.semantic_verification_status is CheckStatus.PASSED:
            return "SEMANTICALLY VERIFIED"
        if self.compilation_status is CompilationStatus.COMPILED_ONLY:
            return "COMPILED ONLY"
        return "UNVERIFIED"

    def summary_lines(self) -> tuple[str, ...]:
        """Concise human-readable lines suitable for Glyph/TUI card rendering."""
        lines = [
            f"Witness  {self.witness_id} · {self.theorem_title}",
            f"Target   {self.target_path} ({self.target_sha256[:12]})",
            f"Badge    [{self.trust_badge}] {self.trust_banner}",
        ]
        if self.parameters:
            params_text = " · ".join(
                f"{p.name}={p.value}{(' ' + p.unit) if p.unit else ''} ({p.status})"
                for p in self.parameters
            )
            lines.append(f"Params   {params_text}")
        failed_checks = [c for c in self.boundary_checks if not c.passed]
        lines.append(
            f"Checks   {len(self.boundary_checks) - len(failed_checks)}/{len(self.boundary_checks)} passed"
        )
        if self.mismatch_risks:
            risk_text = "; ".join(f"[{r.severity.upper()}] {r.title}" for r in self.mismatch_risks)
            lines.append(f"Risks    {risk_text}")
        else:
            lines.append("Risks    none flagged")
        return tuple(lines)

    def to_glyph_payload(self) -> dict[str, Any]:
        """Serialize into a typed ``Proof & Review`` Glyph widget payload."""
        return {
            "widget": "witness-inspector",
            "witness_id": self.witness_id,
            "theorem_title": self.theorem_title,
            "target_path": self.target_path,
            "target_sha256": self.target_sha256,
            "short_sha256": self.target_sha256[:12],
            "trust_badge": self.trust_badge,
            "trust_banner": self.trust_banner,
            "compilation_status": self.compilation_status.value,
            "semantic_verification_status": self.semantic_verification_status.value,
            "stale": self.stale,
            "has_blocking_risks": self.has_blocking_risks,
            "parameters": [param.to_dict() for param in self.parameters],
            "boundary_checks": [check.to_dict() for check in self.boundary_checks],
            "mismatch_risks": [risk.to_dict() for risk in self.mismatch_risks],
            "summary_lines": list(self.summary_lines()),
        }


def build_witness_card(
    ledger: VerificationLedger,
    *,
    witness_id: str,
    theorem_title: str,
    parameters: tuple[WitnessParameter, ...] | list[WitnessParameter],
    boundary_checks: tuple[BoundaryCheck, ...] | list[BoundaryCheck],
    mismatch_risks: tuple[ModelMismatchRisk, ...] | list[ModelMismatchRisk] = (),
) -> WitnessInspectionCard:
    """Build a ``WitnessInspectionCard`` whose trust banner strictly tracks ``ledger``."""
    if ledger.stale:
        banner = STALE_BANNER
    elif ledger.is_semantically_verified:
        banner = "Independent semantic audit passed against exact pinned target SHA-256."
    else:
        banner = COMPILED_ONLY_BANNER
    return WitnessInspectionCard(
        witness_id=witness_id,
        theorem_title=theorem_title,
        target_path=ledger.binding.target_path,
        target_sha256=ledger.binding.sha256,
        compilation_status=ledger.compilation.status,
        semantic_verification_status=ledger.semantic_verification.status,
        stale=ledger.stale,
        trust_banner=banner,
        parameters=tuple(parameters),
        boundary_checks=tuple(boundary_checks),
        mismatch_risks=tuple(mismatch_risks),
    )


def build_cournot_witness_card(
    ledger: VerificationLedger,
    *,
    demand_intercept: float = 120.0,
    demand_slope: float = 1.0,
    marginal_cost: float = 30.0,
) -> WitnessInspectionCard:
    """Construct a textbook synthetic symmetric Cournot duopoly witness card."""
    equilibrium_q = (demand_intercept - marginal_cost) / (3.0 * demand_slope)
    equilibrium_p = demand_intercept - 2.0 * demand_slope * equilibrium_q
    margin = equilibrium_p - marginal_cost
    interior = demand_intercept > marginal_cost and demand_slope > 0.0 and equilibrium_q > 0.0
    params = (
        WitnessParameter("a", demand_intercept, expected_range="a > c", status="ok"),
        WitnessParameter("b", demand_slope, expected_range="b > 0", status="ok" if demand_slope > 0 else "violation"),
        WitnessParameter("c", marginal_cost, expected_range="0 <= c < a", status="ok"),
        WitnessParameter("q*", round(equilibrium_q, 4), unit="units", expected_range="q* > 0", status="ok" if interior else "violation"),
        WitnessParameter("P*", round(equilibrium_p, 4), unit="price", expected_range="P* > c", status="ok" if margin > 0 else "boundary"),
    )
    checks = (
        BoundaryCheck(
            name="positive_slope",
            condition="b > 0",
            observed=f"b = {demand_slope}",
            threshold="> 0",
            passed=demand_slope > 0,
            severity="critical",
        ),
        BoundaryCheck(
            name="interior_equilibrium",
            condition="a > c and q* > 0",
            observed=f"q* = {equilibrium_q:.4f}",
            threshold="> 0",
            passed=interior,
            severity="critical",
        ),
        BoundaryCheck(
            name="positive_markup",
            condition="P* - c > 0",
            observed=f"P* - c = {margin:.4f}",
            threshold="> 0",
            passed=margin > 0,
            severity="warning",
        ),
    )
    risks: list[ModelMismatchRisk] = []
    if margin <= 0:
        risks.append(
            ModelMismatchRisk(
                risk_id="cournot-zero-markup",
                category="vacuous_regime",
                severity="high",
                title="Degenerate zero-markup Cournot regime",
                description="Equilibrium price fails to exceed marginal cost; interiority assumption breaks.",
                assumption_violated="a > c",
                mitigation="Restrict theorem hypotheses to strictly profitable interior demand (a > c).",
            )
        )
    return build_witness_card(
        ledger,
        witness_id="cournot-symmetric-duopoly",
        theorem_title="Symmetric Cournot Duopoly Equilibrium Uniqueness",
        parameters=params,
        boundary_checks=checks,
        mismatch_risks=risks,
    )


def build_queue_stability_witness_card(
    ledger: VerificationLedger,
    *,
    arrival_rate: float = 9.5,
    service_rate: float = 10.0,
) -> WitnessInspectionCard:
    """Construct a textbook synthetic M/M/1 dynamic queue stability witness card."""
    utilization = arrival_rate / service_rate if service_rate > 0 else float("inf")
    stable = 0.0 <= arrival_rate < service_rate
    near_boundary = stable and utilization >= 0.90
    mean_wait = (
        arrival_rate / (service_rate * (service_rate - arrival_rate))
        if stable
        else float("inf")
    )
    params = (
        WitnessParameter("lambda", arrival_rate, unit="jobs/s", expected_range=">= 0", status="ok" if arrival_rate >= 0 else "violation"),
        WitnessParameter("mu", service_rate, unit="jobs/s", expected_range="> lambda", status="ok" if service_rate > arrival_rate else "violation"),
        WitnessParameter(
            "rho",
            round(utilization, 4) if utilization != float("inf") else "inf",
            expected_range="0 <= rho < 1",
            status="boundary" if near_boundary else ("ok" if stable else "violation"),
            note="Heavy-traffic boundary regime" if near_boundary else "",
        ),
        WitnessParameter(
            "W_q",
            round(mean_wait, 4) if stable else "unbounded",
            unit="s",
            expected_range="finite",
            status="boundary" if near_boundary else ("ok" if stable else "violation"),
        ),
    )
    checks = (
        BoundaryCheck(
            name="positive_service_rate",
            condition="mu > 0",
            observed=f"mu = {service_rate}",
            threshold="> 0",
            passed=service_rate > 0,
            severity="critical",
        ),
        BoundaryCheck(
            name="ergodic_stability",
            condition="rho = lambda / mu < 1",
            observed=f"rho = {utilization:.4f}" if utilization != float("inf") else "rho = inf",
            threshold="< 1.0",
            passed=stable,
            severity="critical",
        ),
        BoundaryCheck(
            name="heavy_traffic_margin",
            condition="1 - rho >= 0.10",
            observed=f"1 - rho = {1.0 - utilization:.4f}" if utilization != float("inf") else "n/a",
            threshold=">= 0.10",
            passed=stable and (1.0 - utilization) >= 0.10,
            severity="warning",
        ),
    )
    risks: list[ModelMismatchRisk] = []
    if not stable:
        risks.append(
            ModelMismatchRisk(
                risk_id="queue-unstable-load",
                category="assumption_gap",
                severity="critical",
                title="Queue utilization exceeds stability threshold",
                description="Arrival rate meets or exceeds service capacity; stationary distribution does not exist.",
                assumption_violated="rho = lambda / mu < 1",
                mitigation="Enforce strict inequality lambda < mu in formal theorem preconditions.",
            )
        )
    elif near_boundary:
        risks.append(
            ModelMismatchRisk(
                risk_id="queue-heavy-traffic",
                category="boundary_sensitivity",
                severity="medium",
                title="Heavy-traffic boundary sensitivity near rho = 1",
                description="Utilization is near capacity; discrete-time approximations diverge rapidly from continuous M/M/1 waiting times.",
                assumption_violated="continuous-time memoryless arrivals",
                mitigation="Check whether the economic model assumes discrete-time batching or finite buffers.",
            )
        )
    return build_witness_card(
        ledger,
        witness_id="mm1-queue-stability",
        theorem_title="M/M/1 Dynamic Queue Ergodic Stability & Waiting Time",
        parameters=params,
        boundary_checks=checks,
        mismatch_risks=risks,
    )
