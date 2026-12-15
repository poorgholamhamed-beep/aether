"""Experiment helpers shared by the API and the workers.

Nothing here imports FastAPI: the decision contract must stay usable from an RQ
worker and from tests with no web layer at all.
"""

from __future__ import annotations

from typing import Any

from app.services import decision_engine as de
from app.services.evidence import canonical_json, digest
from app.services.policies import PLATFORM_DEFAULT_CONSTRAINTS


def _edge_sort_key(edge: Any) -> str:
    return canonical_json(edge)


def instance_hash(problem: dict[str, Any]) -> str:
    """Stable hash of the problem instance, canonicalized.

    ``instance_hash`` is embedded in the specification, so it is computed over a
    copy with the hash itself removed. Graph edge order is semantically
    meaningless, so edges are sorted by canonical form before hashing (rule 7);
    evidence canonicalization itself is left unchanged so existing records keep
    verifying.
    """
    payload = {k: v for k, v in problem.items() if k != "instance_hash"}
    edges = payload.get("edges")
    if isinstance(edges, (list, tuple)):
        payload = {**payload, "edges": sorted(edges, key=_edge_sort_key)}
    instance = payload.get("instance")
    if isinstance(instance, dict) and isinstance(instance.get("edges"), (list, tuple)):
        payload = {
            **payload,
            "instance": {
                **instance,
                "edges": sorted(instance["edges"], key=_edge_sort_key),
            },
        }
    return digest(payload)


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_estimate(raw: Any) -> dict[str, Any] | None:
    """Normalise an estimate that may be a bare number or a tagged object.

    A spec written by hand, or by a client that only knows the number, carries
    ``"quality_estimate": 0.9``. The engine needs a ``provenance`` tag, so a bare
    number is wrapped here as ``estimated`` -- the weakest tag, which is the honest
    reading of a figure nobody measured. Before this, a bare number reached the
    engine and raised ``TypeError: 'float' object is not subscriptable`` on submit.
    """
    if raw is None or isinstance(raw, dict):
        return raw
    return {"value": raw, "provenance": "estimated"}


def _scale_per_evaluation_estimate(raw: Any, evaluations: int) -> dict[str, Any] | None:
    """Aggregate a per-circuit cost/runtime estimate for an optimizer run."""
    estimate = _as_estimate(raw)
    if estimate is None or evaluations == 1:
        return estimate
    scaled = dict(estimate)
    if "value" in scaled:
        scaled["value"] = _float(scaled["value"]) * evaluations
    if scaled.get("ci95"):
        low, high = scaled["ci95"]
        scaled["ci95"] = [_float(low) * evaluations, _float(high) * evaluations]
    return scaled


def build_evaluation(
    spec: dict[str, Any], baseline_result: dict[str, Any]
) -> de.Evaluation:
    """Turn a stored specification plus a baseline result into an Evaluation.

    Missing candidate details fall back to the platform defaults, and every
    estimate is tagged with its provenance before it reaches the engine.
    """
    problem = spec.get("problem", {})
    candidate_spec = spec.get("candidate", {}) or {}
    optimizer_spec = candidate_spec.get("optimizer")
    optimizer_evaluations = (
        int((optimizer_spec or {}).get("max_evaluations", 8))
        if optimizer_spec is not None
        else 1
    )
    n_nodes = int(problem.get("n_nodes", 0))

    candidate = de.Candidate(
        candidate_id=str(candidate_spec.get("id", "candidate-1")),
        instance_hash=problem.get("instance_hash", ""),
        backend=str(candidate_spec.get("backend", "aer_simulator")),
        qubits=int(candidate_spec.get("qubits", n_nodes)),
        depth=int(candidate_spec.get("depth", 0)),
        shots=int(candidate_spec.get("shots", 1024)),
        framework=str(candidate_spec.get("framework", "qiskit")),
    )

    baseline = de.Baseline(
        instance_hash=problem.get("instance_hash", ""),
        cut_value=_float(baseline_result.get("cut_value")),
        exact=bool(baseline_result.get("exact", True)),
        approximation_gap=_float(baseline_result.get("approximation_gap")),
        method=str(baseline_result.get("method", "")),
        seed=baseline_result.get("seed"),
    )

    constraints: list[de.Constraint] = []
    for raw in spec.get("constraints", []) or []:
        try:
            constraints.append(
                de.Constraint(
                    code=str(raw["code"]),
                    kind=str(raw.get("kind", "policy")),
                    severity=de.Severity(str(raw.get("severity", "hard"))),
                    limit=float(raw["limit"]),
                    operator=de.Operator(str(raw.get("operator", "<="))),
                    metric=raw.get("metric"),
                )
            )
        except (KeyError, ValueError):
            # A malformed constraint is not silently dropped: it becomes a hard
            # policy failure, which is the safe direction.
            constraints.append(
                de.Constraint(
                    code="MALFORMED_CONSTRAINT",
                    kind="policy",
                    severity=de.Severity.HARD,
                    limit=0.0,
                    operator=de.Operator.LE,
                    metric=str(raw.get("code", "MALFORMED_CONSTRAINT")),
                )
            )

    # Platform defaults always apply; user constraints only add restrictions.
    constraints = list(PLATFORM_DEFAULT_CONSTRAINTS) + constraints

    # For an opt-in multi-evaluation optimizer, supplied cost/runtime figures are
    # estimates for one circuit evaluation. Aggregate them before the decision
    # engine applies its hard ceilings; it remains the only approval authority.
    cost = _scale_per_evaluation_estimate(candidate_spec.get("cost_estimate"), optimizer_evaluations)
    runtime = _scale_per_evaluation_estimate(candidate_spec.get("runtime_estimate"), optimizer_evaluations)
    quality = _as_estimate(candidate_spec.get("quality_estimate"))

    return de.Evaluation(
        candidate=candidate,
        baseline=baseline,
        constraints=tuple(constraints),
        cost=(
            de.Estimate(
                value=_float(cost["value"]),
                provenance=de.Provenance(str(cost.get("provenance", "estimated"))),
                ci95=tuple(cost["ci95"]) if cost.get("ci95") else None,
            )
            if cost
            else None
        ),
        runtime=(
            de.Estimate(
                value=_float(runtime["value"]),
                provenance=de.Provenance(str(runtime.get("provenance", "estimated"))),
                ci95=tuple(runtime["ci95"]) if runtime.get("ci95") else None,
            )
            if runtime
            else None
        ),
        quality=(
            de.Estimate(
                value=_float(quality["value"]),
                provenance=de.Provenance(str(quality.get("provenance", "estimated"))),
                ci95=tuple(quality["ci95"]) if quality.get("ci95") else None,
                method=str(quality.get("method", "")),
                shots=quality.get("shots"),
                seed=quality.get("seed"),
            )
            if quality
            else None
        ),
        cost_pessimistic=(
            _float(candidate_spec["cost_pessimistic"]) * optimizer_evaluations
            if candidate_spec.get("cost_pessimistic") is not None
            else None
        ),
        runtime_pessimistic=(
            _float(candidate_spec["runtime_pessimistic"]) * optimizer_evaluations
            if candidate_spec.get("runtime_pessimistic") is not None
            else None
        ),
    )


def comparison_quality(baseline: dict[str, Any], measurement: dict[str, Any]) -> de.Estimate:
    """Score a measured quantum run against the classical baseline.

    The result is expressed as a **ratio to the baseline**, which is what the
    platform's quality constraints are written against: 1.0 means "as good as the
    classical baseline", 1.02 means "2% better".

    The point estimate is the *best measured cut*, because a quantum run is
    credited with its best observed sample rather than its average one. The
    interval is that estimate plus or minus the measured uncertainty, expressed in
    cut units, so it narrows as shots increase instead of being asserted.

    An interval whose lower bound exceeds 1.0 would mean the candidate beat the
    exact optimum. For MaxCut that is impossible, so it is a defect and is raised
    rather than clamped into a flattering range.
    """
    baseline_cut = _float(baseline.get("cut_value"))
    if baseline_cut <= 0.0:
        raise ValueError(
            "baseline cut value is zero or missing; a ratio to it is undefined"
        )

    best = _float(measurement.get("cut_value"))
    best_ratio = best / baseline_cut
    if best_ratio > 1.0 + 1e-9:
        raise ValueError(
            f"measured cut {best} exceeds the exact baseline {baseline_cut}: "
            "a MaxCut result cannot beat the optimum"
        )

    # `ci95` bounds the probability of sampling the best observed assignment, so
    # the *width* of the interval scales with the optimal cut. It is centred on the
    # measured best cut, not multiplied by it: a hit rate of 0.3 does not mean the
    # candidate scores 30% of the optimum, it means it reaches the optimum 30% of
    # the time. The lower bound can never exceed what was actually produced, and
    # the upper bound can never exceed the optimum.
    low, high = measurement.get("ci95") or (0.0, 1.0)
    low, high = _float(low, 0.0), _float(high, 1.0)
    half_width = max(high - low, 0.0) / 2.0 * baseline_cut
    lower = max(best - half_width, 0.0) / baseline_cut
    upper = min(best + half_width, baseline_cut) / baseline_cut

    return de.Estimate(
        value=best_ratio,
        provenance=de.Provenance.MEASURED,
        ci95=(min(lower, best_ratio), max(upper, best_ratio)),
        method="best_shot_vs_exact_baseline",
        shots=measurement.get("shots"),
        seed=measurement.get("seed"),
    )


def specification_fingerprint(spec: dict[str, Any]) -> str:
    """Hash of the stored specification, for the evidence manifest."""
    return digest(spec)


__all__ = [
    "build_evaluation",
    "canonical_json",
    "comparison_quality",
    "instance_hash",
    "specification_fingerprint",
]
