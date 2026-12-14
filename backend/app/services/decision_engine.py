"""Aether decision engine.

A pure, deterministic evaluator that decides whether a quantum candidate is worth
executing. No database, no network, no clock, no randomness, no I/O.

The contract is defined in ``DECISION_AND_EVIDENCE.md``. In short:

    validate (structural)  -> fail -> Invalid
    hard constraints       -> fail -> REJECTED      (terminal, never queues a job)
    evidence sufficiency   -> weak -> INCONCLUSIVE
    soft constraints (>=2) -> fail -> INCONCLUSIVE
    otherwise                      -> APPROVED

Everything that is not measured carries a provenance tag.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

POLICY_VERSION = "1.0"

# Platform ceilings the user cannot loosen (PROJECT.md section 13/15).
PLATFORM_MAX_QUBITS = 20
PLATFORM_MAX_DEPTH = 4096
PLATFORM_MAX_SHOTS = 65536
PLATFORM_MAX_COST_USD = 0.25
PLATFORM_MAX_RUNTIME_SECONDS = 300.0

# Precision target that separates "underpowered" from "informative".
REQUIRED_CI_HALF_WIDTH = 0.02


# --------------------------------------------------------------------------- #
# Reason codes
# --------------------------------------------------------------------------- #


class ReasonCode(str, Enum):
    """Stable identifiers. Never renumbered, never reused."""

    E_INSTANCE_MISMATCH = "E_INSTANCE_MISMATCH"
    E_BUDGET_COST = "E_BUDGET_COST"
    E_BUDGET_RUNTIME = "E_BUDGET_RUNTIME"
    E_QUALITY_BELOW_THRESHOLD = "E_QUALITY_BELOW_THRESHOLD"
    E_BACKEND_INELIGIBLE = "E_BACKEND_INELIGIBLE"
    E_DEPTH_EXCEEDED = "E_DEPTH_EXCEEDED"
    E_QUBITS_EXCEEDED = "E_QUBITS_EXCEEDED"
    E_POLICY_VIOLATION = "E_POLICY_VIOLATION"

    I_NO_PILOT = "I_NO_PILOT"
    I_CI_STRADDLES_THRESHOLD = "I_CI_STRADDLES_THRESHOLD"
    I_UNDERPOWERED = "I_UNDERPOWERED"
    I_MULTIPLE_SOFT_MISSES = "I_MULTIPLE_SOFT_MISSES"
    I_WITHIN_NOISE_FLOOR = "I_WITHIN_NOISE_FLOOR"
    I_INCONCLUSIVE_CI = "I_INCONCLUSIVE_CI"

    W_SOFT_COST = "W_SOFT_COST"
    W_SOFT_RUNTIME = "W_SOFT_RUNTIME"

    A_ALL_HARD_PASS = "A_ALL_HARD_PASS"
    A_QUALITY_CI_ABOVE = "A_QUALITY_CI_ABOVE"
    A_WITHIN_BUDGET_PESSIMISTIC = "A_WITHIN_BUDGET_PESSIMISTIC"

    X_INTEGRITY_BASELINE_EXACT_BEATEN = "X_INTEGRITY_BASELINE_EXACT_BEATEN"


_EXPLANATIONS: dict[ReasonCode, str] = {
    ReasonCode.E_INSTANCE_MISMATCH: "The candidate and the baseline were evaluated on different problem instances ({candidate_hash} vs {baseline_hash}).",
    ReasonCode.E_BUDGET_COST: "Estimated cost {value} exceeds the hard budget of {limit}.",
    ReasonCode.E_BUDGET_RUNTIME: "Estimated runtime {value} s exceeds the hard budget of {limit} s.",
    ReasonCode.E_QUALITY_BELOW_THRESHOLD: "The lower bound of the quality estimate ({value}) is below the required threshold of {limit}.",
    ReasonCode.E_BACKEND_INELIGIBLE: "The candidate cannot run on the target backend ({value}).",
    ReasonCode.E_DEPTH_EXCEEDED: "Transpiled circuit depth {value} exceeds the platform ceiling of {limit}.",
    ReasonCode.E_QUBITS_EXCEEDED: "Qubit count {value} exceeds the platform ceiling of {limit}.",
    ReasonCode.E_POLICY_VIOLATION: "The candidate violates platform policy: {value}.",
    ReasonCode.I_NO_PILOT: "No pilot run and no recorded prior exists for this candidate, so its quality is unknown.",
    ReasonCode.I_CI_STRADDLES_THRESHOLD: "The quality estimate {value} has a 95% interval of [{low}, {high}], which includes the threshold {limit}.",
    ReasonCode.I_UNDERPOWERED: "The pilot's 95% interval half-width ({value}) is wider than the required precision ({limit}).",
    ReasonCode.I_MULTIPLE_SOFT_MISSES: "{value} soft constraints failed, so the candidate is not understood well enough to spend budget on.",
    ReasonCode.I_WITHIN_NOISE_FLOOR: "The estimated gain ({value}) is inside the baseline's own approximation gap ({limit}).",
    ReasonCode.I_INCONCLUSIVE_CI: "The measured result's interval [{low}, {high}] does not separate the candidate from the threshold {limit}.",
    ReasonCode.W_SOFT_COST: "Estimated cost {value} misses the soft budget of {limit}.",
    ReasonCode.W_SOFT_RUNTIME: "Estimated runtime {value} s misses the soft budget of {limit} s.",
    ReasonCode.A_ALL_HARD_PASS: "Every hard constraint passed.",
    ReasonCode.A_QUALITY_CI_ABOVE: "The lower bound of the quality estimate ({value}) clears the threshold of {limit}.",
    ReasonCode.A_WITHIN_BUDGET_PESSIMISTIC: "Cost and runtime stay inside budget even at the pessimistic estimate.",
    ReasonCode.X_INTEGRITY_BASELINE_EXACT_BEATEN: "The measured result appears to beat an exact baseline; this is a pipeline defect, not a result.",
}


def explain(code: ReasonCode, **params: Any) -> str:
    """Fill a reason code's explanation template.

    Deterministic: the same code and numbers always give the same sentence.
    """
    template = _EXPLANATIONS[code]
    try:
        return template.format(**params)
    except (KeyError, IndexError):  # pragma: no cover - defensive
        return template


# --------------------------------------------------------------------------- #
# Input records
# --------------------------------------------------------------------------- #


class Outcome(str, Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Severity(str, Enum):
    HARD = "hard"
    SOFT = "soft"


class Operator(str, Enum):
    LE = "<="
    GE = ">="
    LT = "<"
    GT = ">"


class Provenance(str, Enum):
    ESTIMATED = "estimated"
    MEASURED = "measured"
    PRIOR = "prior"


@dataclass(frozen=True)
class Constraint:
    code: str
    kind: str  # budget | quality | evidence | eligibility | policy
    severity: Severity
    limit: float
    operator: Operator = Operator.LE
    metric: str | None = None

    def check(self, value: float) -> bool:
        op = self.operator
        if op is Operator.LE:
            return value <= self.limit
        if op is Operator.GE:
            return value >= self.limit
        if op is Operator.LT:
            return value < self.limit
        if op is Operator.GT:
            return value > self.limit
        raise ValueError(f"unknown operator {op!r}")


@dataclass(frozen=True)
class Estimate:
    """A number that is not a raw measurement, with its uncertainty."""

    value: float
    provenance: Provenance
    ci95: tuple[float, float] | None = None
    method: str = ""
    shots: int | None = None
    seed: int | None = None

    @property
    def lower(self) -> float:
        return self.ci95[0] if self.ci95 else self.value

    @property
    def upper(self) -> float:
        return self.ci95[1] if self.ci95 else self.value

    @property
    def half_width(self) -> float:
        return (self.upper - self.lower) / 2.0


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    instance_hash: str
    backend: str
    qubits: int
    depth: int
    shots: int
    framework: str = "qiskit"

    def structural_failures(self) -> list[ReasonCode]:
        failures: list[ReasonCode] = []
        if self.qubits <= 0:
            failures.append(ReasonCode.E_POLICY_VIOLATION)
        elif self.qubits > PLATFORM_MAX_QUBITS:
            failures.append(ReasonCode.E_QUBITS_EXCEEDED)
        if self.depth < 0:
            failures.append(ReasonCode.E_POLICY_VIOLATION)
        elif self.depth > PLATFORM_MAX_DEPTH:
            failures.append(ReasonCode.E_DEPTH_EXCEEDED)
        if self.shots <= 0 or self.shots > PLATFORM_MAX_SHOTS:
            failures.append(ReasonCode.E_POLICY_VIOLATION)
        return failures


@dataclass(frozen=True)
class Baseline:
    """The classical reference for the same instance."""

    instance_hash: str
    cut_value: float
    exact: bool = True
    approximation_gap: float = 0.0  # relative, e.g. 0.01 == 1%
    method: str = ""
    seed: int | None = None


@dataclass(frozen=True)
class Evaluation:
    """Everything the engine needs. Built by the orchestrator, never by the engine."""

    candidate: Candidate
    baseline: Baseline
    constraints: tuple[Constraint, ...]
    eligible_backends: tuple[str, ...] = ("aer_simulator",)

    cost: Estimate | None = None
    runtime: Estimate | None = None
    quality: Estimate | None = None  # ratio vs baseline, >1 means better

    # Post-run measurement, when evaluating a finished experiment.
    measured_quality: Estimate | None = None

    # Optimistic and pessimistic bounds of the static cost model, if available.
    cost_pessimistic: float | None = None
    runtime_pessimistic: float | None = None


# --------------------------------------------------------------------------- #
# Output record
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Finding:
    code: ReasonCode
    message: str
    constraint_code: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "constraint_code": self.constraint_code,
        }


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    policy_version: str
    findings: tuple[Finding, ...]
    quality: Estimate | None = None
    cost: Estimate | None = None
    runtime: Estimate | None = None
    may_queue_quantum_job: bool = False

    def codes(self) -> tuple[str, ...]:
        return tuple(f.code.value for f in self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "policy_version": self.policy_version,
            "findings": [f.as_dict() for f in self.findings],
            "quality": _estimate_dict(self.quality),
            "cost": _estimate_dict(self.cost),
            "runtime": _estimate_dict(self.runtime),
            "may_queue_quantum_job": self.may_queue_quantum_job,
        }


def _estimate_dict(e: Estimate | None) -> dict[str, Any] | None:
    if e is None:
        return None
    return {
        "value": e.value,
        "ci95": list(e.ci95) if e.ci95 else None,
        "method": e.method,
        "shots": e.shots,
        "seed": e.seed,
        "provenance": e.provenance.value,
        "measured": e.provenance is Provenance.MEASURED,
    }


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #


def evaluate(ev: Evaluation) -> Decision:
    """Evaluate a candidate. Pure and deterministic.

    Order of evaluation is normative (see DECISION_AND_EVIDENCE.md section 4.4).
    """
    findings: list[Finding] = []

    # -- 0. structural validity -------------------------------------------- #
    structural = ev.candidate.structural_failures()
    if structural:
        return _rejected(_structural_findings(ev, structural), ev)

    if ev.candidate.instance_hash != ev.baseline.instance_hash:
        findings.append(
            Finding(
                ReasonCode.E_INSTANCE_MISMATCH,
                explain(
                    ReasonCode.E_INSTANCE_MISMATCH,
                    candidate_hash=ev.candidate.instance_hash,
                    baseline_hash=ev.baseline.instance_hash,
                ),
            )
        )
        return _rejected(findings, ev)

    # -- 0b. evidence record integrity ------------------------------------- #
    invalid_estimates = _invalid_estimate_findings(ev)
    if invalid_estimates:
        findings.extend(invalid_estimates)
        return _rejected(findings, ev)

    forged_provenance = _forged_provenance_findings(ev)
    if forged_provenance:
        findings.extend(forged_provenance)
        return _rejected(findings, ev)

    # -- 1. hard constraints ------------------------------------------------ #
    hard_failures, soft_failures = _check_constraints(ev)
    if hard_failures:
        findings.extend(hard_failures)
        return _rejected(findings, ev)

    findings.append(
        Finding(ReasonCode.A_ALL_HARD_PASS, explain(ReasonCode.A_ALL_HARD_PASS))
    )
    findings.extend(soft_failures)
    quality = _display_quality(ev)

    # -- 2. evidence sufficiency -------------------------------------------- #
    inconclusive = _inconclusive_reasons(ev, soft_failures)
    if ev.measured_quality is not None:
        inconclusive.extend(_measured_ci_reason(ev.measured_quality, _quality_threshold(ev)))
    if inconclusive:
        findings.extend(inconclusive)
        return Decision(
            outcome=Outcome.INCONCLUSIVE,
            policy_version=POLICY_VERSION,
            findings=tuple(findings),
            quality=quality,
            cost=ev.cost,
            runtime=ev.runtime,
            may_queue_quantum_job=False,
        )

    # -- 3. approved -------------------------------------------------------- #
    if quality is not None and quality.ci95 is not None:
        threshold = _quality_threshold(ev)
        if threshold is not None:
            findings.append(
                Finding(
                    ReasonCode.A_QUALITY_CI_ABOVE,
                    explain(
                        ReasonCode.A_QUALITY_CI_ABOVE,
                        value=_round(quality.lower),
                        limit=_round(threshold),
                    ),
                )
            )
    findings.append(
        Finding(
            ReasonCode.A_WITHIN_BUDGET_PESSIMISTIC,
            explain(ReasonCode.A_WITHIN_BUDGET_PESSIMISTIC),
        )
    )
    return Decision(
        outcome=Outcome.APPROVED,
        policy_version=POLICY_VERSION,
        findings=tuple(findings),
        quality=_display_quality(ev),
        cost=ev.cost,
        runtime=ev.runtime,
        may_queue_quantum_job=True,
    )


def _structural_findings(ev: Evaluation, codes: Iterable[ReasonCode]) -> list[Finding]:
    out: list[Finding] = []
    for code in codes:
        if code is ReasonCode.E_QUBITS_EXCEEDED:
            msg = explain(code, value=ev.candidate.qubits, limit=PLATFORM_MAX_QUBITS)
        elif code is ReasonCode.E_DEPTH_EXCEEDED:
            msg = explain(code, value=ev.candidate.depth, limit=PLATFORM_MAX_DEPTH)
        elif code is ReasonCode.E_POLICY_VIOLATION and ev.candidate.qubits <= 0:
            msg = explain(code, value=f"qubit count {ev.candidate.qubits} must be positive")
        elif code is ReasonCode.E_POLICY_VIOLATION and ev.candidate.depth < 0:
            msg = explain(code, value=f"circuit depth {ev.candidate.depth} must be non-negative")
        else:
            msg = explain(code, value=f"shots={ev.candidate.shots}")
        out.append(Finding(code, msg))
    return out


def _invalid_estimate_findings(ev: Evaluation) -> list[Finding]:
    """Reject malformed confidence intervals before they can widen a gate."""
    out: list[Finding] = []
    for name, estimate in (
        ("cost", ev.cost),
        ("runtime", ev.runtime),
        ("quality", ev.quality),
        ("measured_quality", ev.measured_quality),
    ):
        if estimate is None or estimate.ci95 is None:
            continue
        if len(estimate.ci95) != 2 or estimate.ci95[0] > estimate.ci95[1]:
            out.append(
                Finding(
                    ReasonCode.E_POLICY_VIOLATION,
                    explain(
                        ReasonCode.E_POLICY_VIOLATION,
                        value=(
                            f"the {name} 95% interval {estimate.ci95!r} is inverted or malformed"
                        ),
                    ),
                )
            )
    return out


def _forged_provenance_findings(ev: Evaluation) -> list[Finding]:
    """A pre-run estimate cannot claim it was measured.

    ``measured`` is reserved for ``measured_quality`` produced by an actual run;
    accepting that label on the pre-run estimate would let a client bypass the
    underpowered-evidence check.
    """
    if (
        ev.measured_quality is None
        and ev.quality is not None
        and ev.quality.provenance is Provenance.MEASURED
    ):
        return [
            Finding(
                ReasonCode.E_POLICY_VIOLATION,
                explain(
                    ReasonCode.E_POLICY_VIOLATION,
                    value="a pre-run quality estimate cannot carry measured provenance",
                ),
            )
        ]
    return []


def _rejected(findings: list[Finding], ev: Evaluation) -> Decision:
    """REJECTED is terminal: no code path from here queues a job."""
    return Decision(
        outcome=Outcome.REJECTED,
        policy_version=POLICY_VERSION,
        findings=tuple(findings),
        quality=ev.quality,
        cost=ev.cost,
        runtime=ev.runtime,
        may_queue_quantum_job=False,
    )


def _check_constraints(ev: Evaluation) -> tuple[list[Finding], list[Finding]]:
    hard: list[Finding] = []
    soft: list[Finding] = []

    for c in ev.constraints:
        value, code_fail = _metric_value(ev, c)
        if code_fail is not None:
            bucket = hard if c.severity is Severity.HARD else soft
            bucket.append(Finding(code_fail, explain(code_fail, value=c.code)))
            continue
        if value is None:
            if (
                c.kind == "budget"
                and c.severity is Severity.HARD
                and (ev.quality is not None or ev.measured_quality is not None)
            ):
                missing = _missing_budget_finding(c)
                if missing is not None:
                    hard.append(missing)
            continue
        if not c.check(value):
            finding = _constraint_finding(ev, c, value)
            if c.severity is Severity.HARD:
                hard.append(finding)
            else:
                soft.append(finding)

    if ev.candidate.backend not in ev.eligible_backends:
        hard.append(
            Finding(
                ReasonCode.E_BACKEND_INELIGIBLE,
                explain(ReasonCode.E_BACKEND_INELIGIBLE, value=ev.candidate.backend),
            )
        )
    return hard, soft


def _display_quality(ev: Evaluation) -> Estimate | None:
    """The number shown to the user: measured when there is one, else the pilot."""
    return ev.measured_quality if ev.measured_quality is not None else ev.quality


def _metric_value(
    ev: Evaluation, c: Constraint
) -> tuple[float | None, ReasonCode | None]:
    """Resolve a constraint to a number.

    Budget checks use the pessimistic estimate, never the point estimate, so a
    candidate cannot pass a budget test on an optimistic rounding.
    """
    if c.kind == "budget":
        if "cost" in c.code.lower():
            if ev.cost is None:
                return None, None
            value = ev.cost_pessimistic if ev.cost_pessimistic is not None else ev.cost.upper
            return value, None
        if "runtime" in c.code.lower() or "time" in c.code.lower():
            if ev.runtime is None:
                return None, None
            value = (
                ev.runtime_pessimistic
                if ev.runtime_pessimistic is not None
                else ev.runtime.upper
            )
            return value, None
        return None, None

    if c.kind == "quality":
        est = ev.measured_quality or ev.quality
        if est is None:
            return None, None
        # Hard quality gates use the lower bound of the interval.
        return (est.lower if c.severity is Severity.HARD else est.value), None

    if c.kind == "evidence":
        if ev.quality is None:
            return None, None
        return ev.quality.value, None

    if c.kind == "eligibility":
        if c.code.lower().endswith("backend"):
            return 1.0 if ev.candidate.backend in ev.eligible_backends else 0.0, None
        return None, None

    if c.kind == "policy":
        # Policy constraints are platform assertions (including malformed user
        # constraints converted to fail-closed policy violations). They evaluate
        # to a violation against the sentinel limit 0.0.
        return 1.0, None

    return None, None


def _missing_budget_finding(c: Constraint) -> Finding | None:
    """Fail closed when budget evidence is absent for an evaluable candidate."""
    name = c.code.upper()
    if "COST" in name:
        return Finding(
            ReasonCode.E_BUDGET_COST,
            "Estimated cost is missing; the hard budget constraint cannot be verified.",
            constraint_code=c.code,
        )
    if "RUNTIME" in name or "TIME" in name:
        return Finding(
            ReasonCode.E_BUDGET_RUNTIME,
            "Estimated runtime is missing; the hard budget constraint cannot be verified.",
            constraint_code=c.code,
        )
    return None


def _constraint_finding(ev: Evaluation, c: Constraint, value: float) -> Finding:
    name = c.code.upper()
    if "COST" in name:
        code = (
            ReasonCode.E_BUDGET_COST
            if c.severity is Severity.HARD
            else ReasonCode.W_SOFT_COST
        )
    elif "RUNTIME" in name or "TIME" in name:
        code = (
            ReasonCode.E_BUDGET_RUNTIME
            if c.severity is Severity.HARD
            else ReasonCode.W_SOFT_RUNTIME
        )
    elif "QUALITY" in name:
        code = ReasonCode.E_QUALITY_BELOW_THRESHOLD
    elif "POLICY" in name:
        code = ReasonCode.E_POLICY_VIOLATION
    elif "BACKEND" in name:
        code = ReasonCode.E_BACKEND_INELIGIBLE
    else:
        code = (
            ReasonCode.E_POLICY_VIOLATION
            if c.severity is Severity.HARD
            else ReasonCode.W_SOFT_COST
        )
    return Finding(
        code,
        explain(code, value=_round(value), limit=_round(c.limit)),
        constraint_code=c.code,
    )


def _quality_threshold(ev: Evaluation) -> float | None:
    for c in ev.constraints:
        if c.kind == "quality" and c.severity is Severity.HARD:
            return c.limit
    return None


def _measured_ci_reason(
    measured: Estimate, threshold: float | None
) -> list[Finding]:
    """Post-run: an interval that does not separate the result from the threshold."""
    if threshold is None or measured.ci95 is None:
        return []
    low, high = measured.ci95
    if low <= threshold <= high:
        return [
            Finding(
                ReasonCode.I_INCONCLUSIVE_CI,
                explain(
                    ReasonCode.I_INCONCLUSIVE_CI,
                    low=_round(low),
                    high=_round(high),
                    limit=_round(threshold),
                ),
            )
        ]
    return []


def _inconclusive_reasons(
    ev: Evaluation, soft_failures: Sequence[Finding]
) -> list[Finding]:
    """Return the reasons the evidence is too weak to justify a full run."""
    out: list[Finding] = []
    # Pre-run reasoning uses the pilot estimate only; a measured result is
    # judged by _measured_ci_reason instead.
    est = ev.quality
    threshold = _quality_threshold(ev)

    # I_NO_PILOT
    if est is None and ev.measured_quality is None:
        out.append(
            Finding(ReasonCode.I_NO_PILOT, explain(ReasonCode.I_NO_PILOT))
        )
        return out

    if est is not None and est.ci95 is not None:
        low, high = est.ci95

        # I_CI_STRADDLES_THRESHOLD
        if threshold is not None and low <= threshold <= high:
            out.append(
                Finding(
                    ReasonCode.I_CI_STRADDLES_THRESHOLD,
                    explain(
                        ReasonCode.I_CI_STRADDLES_THRESHOLD,
                        value=_round(est.value),
                        low=_round(low),
                        high=_round(high),
                        limit=_round(threshold),
                    ),
                )
            )

        # I_UNDERPOWERED
        if est.provenance is Provenance.ESTIMATED and est.half_width > REQUIRED_CI_HALF_WIDTH:
            out.append(
                Finding(
                    ReasonCode.I_UNDERPOWERED,
                    explain(
                        ReasonCode.I_UNDERPOWERED,
                        value=_round(est.half_width),
                        limit=REQUIRED_CI_HALF_WIDTH,
                    ),
                )
            )

        # I_WITHIN_NOISE_FLOOR
        # I_WITHIN_NOISE_FLOOR. A candidate that loses to the baseline is
        # already rejected by the quality gate above; this is about a gain too
        # small to clear the baseline's own approximation gap.
        if not ev.baseline.exact and 0.0 <= est.value - 1.0 < ev.baseline.approximation_gap:
            out.append(
                Finding(
                    ReasonCode.I_WITHIN_NOISE_FLOOR,
                    explain(
                        ReasonCode.I_WITHIN_NOISE_FLOOR,
                        value=_round(est.value - 1.0),
                        limit=_round(ev.baseline.approximation_gap),
                    ),
                )
            )

    # I_MULTIPLE_SOFT_MISSES
    if len(soft_failures) >= 2:
        out.append(
            Finding(
                ReasonCode.I_MULTIPLE_SOFT_MISSES,
                explain(ReasonCode.I_MULTIPLE_SOFT_MISSES, value=len(soft_failures)),
            )
        )

    return out


def _round(x: float, ndigits: int = 6) -> float:
    """Round for display only, never for comparison."""
    if math.isnan(x) or math.isinf(x):
        raise ValueError("non-finite number in decision input")
    return round(x, ndigits)


# --------------------------------------------------------------------------- #
# Guards for the orchestrator
# --------------------------------------------------------------------------- #


class DecisionNotApproved(RuntimeError):
    """Raised when code tries to queue a quantum job without an approval."""


def require_approval(decision: Decision) -> None:
    """Call before queueing any quantum job. There is no other way in."""
    if decision.outcome is not Outcome.APPROVED or not decision.may_queue_quantum_job:
        raise DecisionNotApproved(
            f"refusing to queue a quantum job: decision is {decision.outcome.value}"
            + (f" ({', '.join(decision.codes())})" if decision.findings else "")
        )


# --------------------------------------------------------------------------- #
# Post-run comparison
# --------------------------------------------------------------------------- #


class Verdict(str, Enum):
    PARITY = "parity"
    CLASSICAL_BETTER = "classical_better"
    WITHIN_BASELINE_NOISE = "within_baseline_noise"
    QUANTUM_BETTER_BEYOND_NOISE = "quantum_better_beyond_noise"
    INTEGRITY_VIOLATION = "integrity_violation"


@dataclass(frozen=True)
class Comparison:
    verdict: Verdict
    relative_gain: float
    findings: tuple[Finding, ...] = field(default_factory=tuple)


def compare(
    baseline: Baseline, measured_quality: float, *, tolerance: float = 1e-9
) -> Comparison:
    """Compare a measured result with the baseline.

    A measured improvement over an *exact* baseline is impossible and is reported
    as an integrity violation, never as a result.
    """
    if math.isnan(measured_quality) or math.isinf(measured_quality):
        raise ValueError("non-finite measured quality")

    gain = measured_quality - 1.0
    findings: list[Finding] = []

    if baseline.exact:
        if gain > tolerance:
            findings.append(
                Finding(
                    ReasonCode.X_INTEGRITY_BASELINE_EXACT_BEATEN,
                    explain(ReasonCode.X_INTEGRITY_BASELINE_EXACT_BEATEN),
                )
            )
            return Comparison(Verdict.INTEGRITY_VIOLATION, gain, tuple(findings))
        verdict = Verdict.PARITY if abs(gain) <= tolerance else Verdict.CLASSICAL_BETTER
        return Comparison(verdict, gain, tuple(findings))

    if gain <= -baseline.approximation_gap:
        verdict = Verdict.CLASSICAL_BETTER
    elif gain >= baseline.approximation_gap:
        verdict = Verdict.QUANTUM_BETTER_BEYOND_NOISE
    else:
        verdict = Verdict.WITHIN_BASELINE_NOISE
    return Comparison(verdict, gain, tuple(findings))


__all__ = [
    "POLICY_VERSION",
    "REQUIRED_CI_HALF_WIDTH",
    "Baseline",
    "Candidate",
    "Comparison",
    "Constraint",
    "Decision",
    "DecisionNotApproved",
    "Estimate",
    "Evaluation",
    "Finding",
    "Operator",
    "Outcome",
    "Provenance",
    "ReasonCode",
    "Severity",
    "Verdict",
    "compare",
    "evaluate",
    "explain",
    "require_approval",
]
