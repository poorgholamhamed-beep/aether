"""Tests for the decision engine.

Everything here runs with no database, no network and no simulator, which is the
point of the pure-function design.
"""

from __future__ import annotations

import pytest

from app.services.decision_engine import (
    POLICY_VERSION,
    Baseline,
    Candidate,
    Constraint,
    DecisionNotApproved,
    Estimate,
    Evaluation,
    Operator,
    Outcome,
    Provenance,
    ReasonCode,
    Severity,
    Verdict,
    compare,
    evaluate,
    require_approval,
)

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def candidate(**over) -> Candidate:
    base = dict(
        candidate_id="cand-1",
        instance_hash="sha256:" + "a" * 64,
        backend="aer_simulator",
        qubits=12,
        depth=180,
        shots=4096,
    )
    base.update(over)
    return Candidate(**base)


def baseline(**over) -> Baseline:
    base = dict(
        instance_hash="sha256:" + "a" * 64,
        cut_value=24.0,
        exact=True,
        approximation_gap=0.0,
        method="networkx_exact",
    )
    base.update(over)
    return Baseline(**base)


def constraints(*extra: Constraint) -> tuple[Constraint, ...]:
    return (
        Constraint("MAX_ESTIMATED_COST_USD", "budget", Severity.HARD, 0.05),
        Constraint("MAX_RUNTIME_SECONDS", "budget", Severity.HARD, 120.0),
        Constraint("MIN_QUALITY_VS_BASELINE", "quality", Severity.HARD, 0.98, Operator.GE),
        *extra,
    )


def evaluation(**over) -> Evaluation:
    base = dict(
        candidate=candidate(),
        baseline=baseline(),
        constraints=constraints(),
        cost=Estimate(0.012, Provenance.ESTIMATED, ci95=(0.010, 0.014)),
        runtime=Estimate(9.5, Provenance.ESTIMATED, ci95=(8.0, 11.0)),
        quality=Estimate(
            1.004, Provenance.ESTIMATED, ci95=(0.999, 1.009), method="pilot_bootstrap", shots=256, seed=12345
        ),
    )
    base.update(over)
    return Evaluation(**base)


# --------------------------------------------------------------------------- #
# 1. Determinism
# --------------------------------------------------------------------------- #


def test_evaluate_is_deterministic():
    ev = evaluation()
    first = evaluate(ev).as_dict()
    for _ in range(200):
        assert evaluate(ev).as_dict() == first


def test_dict_key_order_is_stable():
    a = evaluate(evaluation()).as_dict()
    b = evaluate(evaluation()).as_dict()
    assert list(a.keys()) == list(b.keys())


# --------------------------------------------------------------------------- #
# 2. Structural rejection
# --------------------------------------------------------------------------- #


def test_too_many_qubits_rejected():
    d = evaluate(evaluation(candidate=candidate(qubits=21)))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_QUBITS_EXCEEDED.value in d.codes()
    assert d.may_queue_quantum_job is False


def test_depth_exceeded_rejected():
    d = evaluate(evaluation(candidate=candidate(depth=5000)))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_DEPTH_EXCEEDED.value in d.codes()


def test_zero_shots_rejected_as_policy():
    d = evaluate(evaluation(candidate=candidate(shots=0)))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_POLICY_VIOLATION.value in d.codes()


def test_instance_mismatch_rejected():
    ev = evaluation(baseline=baseline(instance_hash="sha256:" + "b" * 64))
    d = evaluate(ev)
    assert d.outcome is Outcome.REJECTED
    assert d.codes() == (ReasonCode.E_INSTANCE_MISMATCH.value,)


# --------------------------------------------------------------------------- #
# 3. Hard constraint rejection
# --------------------------------------------------------------------------- #


def test_cost_over_hard_budget_rejected():
    d = evaluate(evaluation(cost=Estimate(0.09, Provenance.ESTIMATED, ci95=(0.08, 0.10))))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_BUDGET_COST.value in d.codes()


def test_runtime_over_hard_budget_rejected():
    d = evaluate(evaluation(runtime=Estimate(300.0, Provenance.ESTIMATED, ci95=(280.0, 320.0))))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_BUDGET_RUNTIME.value in d.codes()


def test_quality_lower_bound_below_threshold_rejected():
    q = Estimate(0.99, Provenance.ESTIMATED, ci95=(0.96, 1.02), method="pilot_bootstrap", shots=256)
    d = evaluate(evaluation(quality=q))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_QUALITY_BELOW_THRESHOLD.value in d.codes()


def test_backend_not_eligible_rejected():
    d = evaluate(evaluation(candidate=candidate(backend="ibm_brisbane")))
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_BACKEND_INELIGIBLE.value in d.codes()


def test_all_hard_failures_reported_not_just_first():
    ev = evaluation(
        cost=Estimate(0.5, Provenance.ESTIMATED, ci95=(0.4, 0.6)),
        runtime=Estimate(900.0, Provenance.ESTIMATED, ci95=(800.0, 1000.0)),
    )
    d = evaluate(ev)
    assert d.outcome is Outcome.REJECTED
    codes = set(d.codes())
    assert ReasonCode.E_BUDGET_COST.value in codes
    assert ReasonCode.E_BUDGET_RUNTIME.value in codes


# --------------------------------------------------------------------------- #
# 4. Terminality and no-bypass
# --------------------------------------------------------------------------- #


def test_rejected_never_queues():
    for ev in (
        evaluation(candidate=candidate(qubits=99)),
        evaluation(cost=Estimate(9.0, Provenance.ESTIMATED)),
        evaluation(baseline=baseline(instance_hash="sha256:" + "b" * 64)),
    ):
        d = evaluate(ev)
        assert d.outcome is Outcome.REJECTED
        assert d.may_queue_quantum_job is False
        with pytest.raises(DecisionNotApproved):
            require_approval(d)


def test_inconclusive_never_queues():
    d = evaluate(evaluation(quality=Estimate(1.0, Provenance.ESTIMATED, ci95=(0.99, 1.05))))
    assert d.outcome is Outcome.INCONCLUSIVE
    with pytest.raises(DecisionNotApproved):
        require_approval(d)


def test_approved_allows_queueing():
    d = evaluate(evaluation())
    assert d.outcome is Outcome.APPROVED
    assert d.may_queue_quantum_job is True
    require_approval(d)  # does not raise


def test_approval_cannot_be_forged():
    d = evaluate(evaluation())
    forged = type(d)(outcome=Outcome.REJECTED, policy_version=d.policy_version, findings=d.findings, may_queue_quantum_job=True)
    with pytest.raises(DecisionNotApproved):
        require_approval(forged)


# --------------------------------------------------------------------------- #
# 5. INCONCLUSIVE triggers, each in isolation
# --------------------------------------------------------------------------- #


def test_no_pilot_is_inconclusive():
    d = evaluate(evaluation(quality=None))
    assert d.outcome is Outcome.INCONCLUSIVE
    assert ReasonCode.I_NO_PILOT.value in d.codes()


def test_ci_straddles_threshold_is_inconclusive():
    q = Estimate(0.995, Provenance.ESTIMATED, ci95=(0.98, 1.01), method="pilot_bootstrap", shots=512)
    d = evaluate(evaluation(quality=q))
    assert d.outcome is Outcome.INCONCLUSIVE
    assert ReasonCode.I_CI_STRADDLES_THRESHOLD.value in d.codes()


def test_underpowered_is_inconclusive():
    q = Estimate(1.10, Provenance.ESTIMATED, ci95=(1.00, 1.20), method="pilot_bootstrap", shots=64)
    d = evaluate(evaluation(quality=q))
    assert d.outcome is Outcome.INCONCLUSIVE
    assert ReasonCode.I_UNDERPOWERED.value in d.codes()


def test_multiple_soft_misses_is_inconclusive():
    soft = constraints(
        Constraint("MAX_COST_SOFT", "budget", Severity.SOFT, 0.001),
        Constraint("MAX_RUNTIME_SOFT", "budget", Severity.SOFT, 1.0),
    )
    d = evaluate(evaluation(constraints=soft))
    assert d.outcome is Outcome.INCONCLUSIVE
    assert ReasonCode.I_MULTIPLE_SOFT_MISSES.value in d.codes()
    assert ReasonCode.W_SOFT_COST.value in d.codes()
    assert ReasonCode.W_SOFT_RUNTIME.value in d.codes()


def test_single_soft_miss_does_not_block_approval():
    soft = constraints(Constraint("MAX_COST_SOFT", "budget", Severity.SOFT, 0.001))
    d = evaluate(evaluation(constraints=soft))
    assert d.outcome is Outcome.APPROVED
    assert ReasonCode.W_SOFT_COST.value in d.codes()


def test_within_noise_floor_is_inconclusive():
    approx = baseline(exact=False, approximation_gap=0.01, method="networkx_greedy")
    q = Estimate(1.004, Provenance.ESTIMATED, ci95=(1.001, 1.007), method="pilot_bootstrap", shots=512)
    d = evaluate(evaluation(baseline=approx, quality=q))
    assert d.outcome is Outcome.INCONCLUSIVE
    assert ReasonCode.I_WITHIN_NOISE_FLOOR.value in d.codes()


def test_combined_triggers_all_reported():
    approx = baseline(exact=False, approximation_gap=0.05)
    soft = constraints(Constraint("MAX_COST_SOFT", "budget", Severity.SOFT, 0.001))
    q = Estimate(1.02, Provenance.ESTIMATED, ci95=(0.98, 1.05), method="pilot_bootstrap", shots=32)
    d = evaluate(evaluation(baseline=approx, constraints=soft, quality=q))
    assert d.outcome is Outcome.INCONCLUSIVE
    codes = set(d.codes())
    assert ReasonCode.I_CI_STRADDLES_THRESHOLD.value in codes
    assert ReasonCode.I_UNDERPOWERED.value in codes
    assert ReasonCode.I_WITHIN_NOISE_FLOOR.value in codes


# --------------------------------------------------------------------------- #
# 6. Pessimism
# --------------------------------------------------------------------------- #


def test_pessimistic_cost_governs_budget_check():
    # Point estimate is inside budget, pessimistic bound is outside.
    ev = evaluation(
        cost=Estimate(0.04, Provenance.ESTIMATED, ci95=(0.035, 0.045)),
        cost_pessimistic=0.07,
    )
    d = evaluate(ev)
    assert d.outcome is Outcome.REJECTED
    assert ReasonCode.E_BUDGET_COST.value in d.codes()


def test_upper_bound_used_when_no_pessimistic_given():
    ev = evaluation(cost=Estimate(0.04, Provenance.ESTIMATED, ci95=(0.035, 0.06)))
    d = evaluate(ev)
    assert d.outcome is Outcome.REJECTED


# --------------------------------------------------------------------------- #
# 7. Provenance
# --------------------------------------------------------------------------- #


def test_every_number_carries_provenance():
    payload = evaluate(evaluation()).as_dict()
    for key in ("quality", "cost", "runtime"):
        assert payload[key] is not None
        assert payload[key]["provenance"] in {"estimated", "measured", "prior"}
        assert "measured" in payload[key]


def test_measured_result_is_marked_measured():
    ev = evaluation(
        measured_quality=Estimate(1.002, Provenance.MEASURED, ci95=(1.001, 1.003), method="full_run")
    )
    payload = evaluate(ev).as_dict()
    assert payload["quality"]["provenance"] == "measured"
    assert payload["quality"]["measured"] is True


# --------------------------------------------------------------------------- #
# 8. Post-run comparison
# --------------------------------------------------------------------------- #


def test_exact_baseline_parity():
    c = compare(baseline(), 1.0)
    assert c.verdict is Verdict.PARITY


def test_exact_baseline_classical_better():
    c = compare(baseline(), 0.97)
    assert c.verdict is Verdict.CLASSICAL_BETTER


def test_beating_an_exact_baseline_is_an_integrity_violation():
    c = compare(baseline(), 1.02)
    assert c.verdict is Verdict.INTEGRITY_VIOLATION
    assert ReasonCode.X_INTEGRITY_BASELINE_EXACT_BEATEN.value in {
        f.code.value for f in c.findings
    }


def test_approximate_baseline_noise():
    approx = baseline(exact=False, approximation_gap=0.02)
    assert compare(approx, 1.01).verdict is Verdict.WITHIN_BASELINE_NOISE
    assert compare(approx, 1.03).verdict is Verdict.QUANTUM_BETTER_BEYOND_NOISE


# --------------------------------------------------------------------------- #
# 9. Policy and message hygiene
# --------------------------------------------------------------------------- #


def test_policy_version_on_every_decision():
    for ev in (evaluation(), evaluation(quality=None), evaluation(candidate=candidate(qubits=99))):
        assert evaluate(ev).policy_version == POLICY_VERSION


def test_messages_are_filled_not_templates():
    d = evaluate(evaluation(cost=Estimate(0.5, Provenance.ESTIMATED, ci95=(0.4, 0.6))))
    msg = next(f.message for f in d.findings if f.code is ReasonCode.E_BUDGET_COST)
    assert "{" not in msg and "}" not in msg
    # The budget check reports the pessimistic bound (0.6), not the point estimate.
    assert "0.6" in msg


def test_non_finite_input_refused():
    with pytest.raises(ValueError):
        evaluate(evaluation(cost=Estimate(float("nan"), Provenance.ESTIMATED)))
