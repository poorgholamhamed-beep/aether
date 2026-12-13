"""End-to-end demo: specification -> baseline -> decision -> QAOA -> evidence.

Run from the repo root:  .venv/Scripts/python.exe demo/run_demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.services import decision_engine as de  # noqa: E402
from app.services.baseline import exact_maxcut  # noqa: E402
from app.services.evidence import build_record, verify_record  # noqa: E402
from app.services.experiments import build_evaluation, comparison_quality  # noqa: E402
from app.services.quantum import run_maxcut_candidate  # noqa: E402

PENTAGON = {
    "problem_class": "maxcut",
    "n_nodes": 5,
    "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 3, 1.0], [3, 4, 1.0], [4, 0, 1.0]],
}

SPEC = {
    "problem": PENTAGON,
    "candidate": {
        "qubits": 5,
        "depth": 2,
        "shots": 2048,
        "backend": "aer_simulator",
        "seed": 11,
        "cost_estimate": {"value": 0.0, "provenance": "estimated"},
        "runtime_estimate": {"value": 0.5, "provenance": "estimated"},
        "quality_estimate": {"value": 1.02, "provenance": "estimated", "ci95": [1.01, 1.03]},
    },
}


def rule(title: str) -> None:
    print(f"\n{title}\n" + "-" * len(title))


def main() -> None:
    rule("1. classical baseline (exact, n=5)")
    baseline = exact_maxcut(PENTAGON)
    print(json.dumps({k: baseline[k] for k in ("method", "cut_value", "assignment", "exact")}, indent=2))

    rule("2. pre-run decision")
    decision = de.evaluate(build_evaluation(SPEC, baseline))
    print("outcome:", decision.outcome.value)
    for code in decision.codes():
        print("  -", code)
    de.require_approval(decision)
    print("require_approval(): passed, a quantum job may be queued")

    rule("3. QAOA on Aer")
    measurement = run_maxcut_candidate(
        PENTAGON, depth=2, shots=2048, seed=11
    )
    print(
        f"best cut {measurement.cut_value} of {baseline['cut_value']} optimum, "
        f"hit rate {measurement.hit_rate:.3f}, {measurement.shots} shots, "
        f"seed {measurement.seed}"
    )

    rule("4. measured comparison")
    quality = comparison_quality(baseline, measurement.as_dict())
    comparison = de.compare(
        de.Baseline(
            instance_hash="demo",
            cut_value=baseline["cut_value"],
            exact=True,
            approximation_gap=0.0,
            method=baseline["method"],
        ),
        quality.value,
    )
    print(f"ratio to baseline: {quality.value:.4f}  (95% CI {quality.ci95[0]:.4f}-{quality.ci95[1]:.4f})")
    print("verdict:", comparison.verdict.value)
    if comparison.verdict is de.Verdict.QUANTUM_BETTER_BEYOND_NOISE:
        print("!! this would be an integrity violation against an exact baseline")
    else:
        print("no advantage claimed: the candidate did not beat the exact baseline")

    rule("5. evidence record")
    record = build_record(
        experiment_id="demo-experiment",
        tenant_id="demo-tenant",
        created_at="2026-12-13T00:00:00+00:00",
        policy_version=decision.policy_version,
        sections={
            "specification": SPEC,
            "instance": {"instance_hash": "demo", "n_nodes": 5, "n_edges": 5},
            "baseline": baseline,
            "candidate": SPEC["candidate"],
            "decision": {
                "outcome": decision.outcome.value,
                "reason_codes": list(decision.codes()),
                "policy_version": decision.policy_version,
            },
            "quantum_run": measurement.as_dict(),
            "comparison": {
                "verdict": comparison.verdict.value,
                "relative_gain": comparison.relative_gain,
                "quality": {
                    "value": quality.value,
                    "provenance": quality.provenance.value,
                    "ci95": list(quality.ci95 or ()),
                },
            },
            "environment": {
                "platform_version": "0.1.0",
                "python_version": sys.version.split()[0],
                "qiskit_version": measurement.simulator_version,
                "aer_version": measurement.simulator_version,
                "simulator": "aer_simulator",
                "noise_model": "none",
                "git_commit": "demo",
            },
        },
    )
    payload = record.to_dict()
    print("content_hash :", payload["content_hash"])
    print("manifest_hash:", payload["manifest_hash"])
    verify_record(payload)
    print("verify_record(): OK")

    rule("6. tamper check")
    tampered = json.loads(json.dumps(payload))
    tampered["sections"]["quantum_run"]["cut_value"] = 99.0
    try:
        verify_record(tampered)
    except Exception as exc:
        print("a tampered record is rejected:", type(exc).__name__, "-", str(exc)[:70])
    else:
        print("!! the tampered record verified: this is a bug")


if __name__ == "__main__":
    main()
