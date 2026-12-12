"""End-to-end demo of the decision engine and evidence model.

Run from the repository root:
    .venv/Scripts/python.exe demo.py
"""

import sys

sys.path.insert(0, "backend")

from app.services.decision_engine import (  # noqa: E402
    POLICY_VERSION,
    Baseline,
    Candidate,
    Constraint,
    Estimate,
    Evaluation,
    Operator,
    Provenance,
    Severity,
    compare,
    evaluate,
)
from app.services.evidence import build_record, verify_chain  # noqa: E402

HASH = "sha256:" + "a" * 64

candidate = Candidate("cand-1", HASH, "aer_simulator", 12, 180, 4096)
baseline = Baseline(HASH, 24.0, exact=True, method="networkx_exact")
constraints = (
    Constraint("MAX_ESTIMATED_COST_USD", "budget", Severity.HARD, 0.05),
    Constraint("MAX_RUNTIME_SECONDS", "budget", Severity.HARD, 120.0),
    Constraint("MIN_QUALITY_VS_BASELINE", "quality", Severity.HARD, 0.98, Operator.GE),
)

evaluation = Evaluation(
    candidate=candidate,
    baseline=baseline,
    constraints=constraints,
    cost=Estimate(0.012, Provenance.ESTIMATED, ci95=(0.010, 0.014)),
    runtime=Estimate(9.5, Provenance.ESTIMATED, ci95=(8.0, 11.0)),
    quality=Estimate(
        1.004,
        Provenance.ESTIMATED,
        ci95=(0.999, 1.009),
        method="pilot_bootstrap",
        shots=256,
        seed=12345,
    ),
)

decision = evaluate(evaluation)
print(f"OUTCOME: {decision.outcome.value}  | may queue quantum job: {decision.may_queue_quantum_job}")
for finding in decision.findings:
    print(f"   {finding.code.value:<28} {finding.message}")

print(f"\npost-run comparison vs exact baseline: {compare(baseline, 1.0).verdict.value}")

record = build_record(
    experiment_id="exp-1",
    tenant_id="tenant-1",
    created_at="2026-12-12T00:00:00Z",
    policy_version=POLICY_VERSION,
    sections={
        "specification": {"name": "triangle maxcut"},
        "instance": {"n_nodes": 3},
        "baseline": {"cut_value": 2.0, "exact": True},
        "candidate": {"qubits": 3, "depth": 12},
        "decision": decision.as_dict(),
        "quantum_run": {"cut_value": 2.0},
        "comparison": {"verdict": "parity"},
        "environment": {
            "platform_version": "0.1.0",
            "python_version": "3.12.4",
            "qiskit_version": "1.2.0",
            "aer_version": "0.15.1",
            "simulator": "aer_simulator",
            "noise_model": "none",
            "git_commit": "ceef9bb",
        },
    },
)
print(f"\ncontent_hash:  {record.content_hash}")
print(f"manifest_hash: {record.manifest_hash}")
verify_chain([record.to_dict()])
print("chain: verified")
