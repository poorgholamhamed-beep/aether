"""Experiment helpers shared by the API and the workers.

Nothing here imports FastAPI: the decision contract must stay usable from an RQ
worker and from tests with no web layer at all.
"""

from __future__ import annotations

from typing import Any

from app.services import decision_engine as de
from app.services.evidence import canonical_json, digest
from app.services.policies import PLATFORM_DEFAULT_CONSTRAINTS


def instance_hash(problem: dict[str, Any]) -> str:
    """Stable hash of the problem instance, canonicalized.

    ``instance_hash`` is embedded in the specification, so it is computed over a
    copy with the hash itself removed.
    """
    payload = {k: v for k, v in problem.items() if k != "instance_hash"}
    return digest(payload)


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_evaluation(
    spec: dict[str, Any], baseline_result: dict[str, Any]
) -> de.Evaluation:
    """Turn a stored specification plus a baseline result into an Evaluation.

    Missing candidate details fall back to the platform defaults, and every
    estimate is tagged with its provenance before it reaches the engine.
    """
    problem = spec.get("problem", {})
    candidate_spec = spec.get("candidate", {}) or {}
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
                    code=str(raw.get("code", "MALFORMED_CONSTRAINT")),
                    kind="policy",
                    severity=de.Severity.HARD,
                    limit=0.0,
                    operator=de.Operator.LE,
                )
            )

    if not constraints:
        constraints = list(PLATFORM_DEFAULT_CONSTRAINTS)

    cost = candidate_spec.get("cost_estimate")
    runtime = candidate_spec.get("runtime_estimate")
    quality = candidate_spec.get("quality_estimate")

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
        cost_pessimistic=candidate_spec.get("cost_pessimistic"),
        runtime_pessimistic=candidate_spec.get("runtime_pessimistic"),
    )


def specification_fingerprint(spec: dict[str, Any]) -> str:
    """Hash of the stored specification, for the evidence manifest."""
    return digest(spec)


__all__ = ["build_evaluation", "canonical_json", "instance_hash", "specification_fingerprint"]
