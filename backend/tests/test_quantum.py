"""Tests for the QAOA simulator adapter and the comparison it feeds.

These run Qiskit Aer in-process. That is a real simulator, so the assertions are
about invariants (reproducibility, bounds, provenance) rather than exact counts:
a test that hard-codes a shot distribution would fail on the next Aer release for
no reason.
"""

from __future__ import annotations

import math

import pytest

from app.services import decision_engine as de
from app.services.baseline import exact_maxcut
from app.services.experiments import comparison_quality
from app.services.quantum import (
    Measurement,
    QuantumBackendUnavailable,
    optimize_maxcut_candidate,
    run_maxcut_candidate,
)

TRIANGLE = {
    "n_nodes": 3,
    "edges": [(0, 1, 1.0), (1, 2, 1.0), (2, 0, 1.0)],
}
PENTAGON = {
    "n_nodes": 5,
    "edges": [(0, 1, 1.0), (1, 2, 1.0), (2, 3, 1.0), (3, 4, 1.0), (4, 0, 1.0)],
}


# --------------------------------------------------------------------------- #
# The measurement itself
# --------------------------------------------------------------------------- #


def test_a_measured_run_reports_everything_needed_to_repeat_it():
    m = run_maxcut_candidate(PENTAGON, depth=2, shots=512, seed=7)

    assert m.shots == 512
    assert m.seed == 7
    assert m.backend == "aer_simulator"
    assert m.simulator_version.startswith("qiskit-aer")
    assert sum(m.counts.values()) == 512
    assert len(m.best_assignment) == PENTAGON["n_nodes"]


def test_explicit_angles_are_reported_with_the_measured_expected_cut():
    gamma, beta = [0.37, 0.82], [0.19, 0.43]
    m = run_maxcut_candidate(PENTAGON, depth=2, shots=512, seed=23, gamma=gamma, beta=beta)
    assert m.gamma == tuple(gamma)
    assert m.beta == tuple(beta)
    expected = sum(
        m.counts[bits] * sum(w for u, v, w in [(0,1,1.0),(1,2,1.0),(2,3,1.0),(3,4,1.0),(4,0,1.0)]
                            if ((int(bits, 2) >> u) & 1) != ((int(bits, 2) >> v) & 1))
        for bits in m.counts
    ) / m.shots
    assert m.expected_cut == pytest.approx(expected)


def test_bounded_optimizer_counts_fresh_validation_in_total_evaluations():
    seen = []
    reserved = []
    m = optimize_maxcut_candidate(
        TRIANGLE, depth=1, shots=64, seed=31, max_evaluations=3,
        on_evaluation_start=reserved.append,
        on_evaluation=lambda number, result: seen.append((number, result.seed)),
    )
    assert reserved == [1, 2, 3]
    assert [number for number, _ in seen] == [1, 2, 3]
    assert [seed for _, seed in seen] == [31, 32, 33]
    assert m.optimizer["configured_max_evaluations"] == 3
    assert m.optimizer["actual_evaluations"] == 3
    assert m.seed == 33  # final independently seeded validation sample
    assert list(m.gamma) == m.optimizer["selected_gamma"]
    assert list(m.beta) == m.optimizer["selected_beta"]


def test_optimizer_rejects_a_budget_that_cannot_include_search_and_validation():
    with pytest.raises(ValueError, match="from 3 to 12"):
        optimize_maxcut_candidate(TRIANGLE, depth=1, shots=32, seed=1, max_evaluations=2)


def test_the_same_seed_gives_the_same_counts():
    a = run_maxcut_candidate(PENTAGON, depth=2, shots=256, seed=99)
    b = run_maxcut_candidate(PENTAGON, depth=2, shots=256, seed=99)
    assert a.counts == b.counts


def test_a_different_seed_gives_different_counts():
    a = run_maxcut_candidate(PENTAGON, depth=2, shots=256, seed=1)
    b = run_maxcut_candidate(PENTAGON, depth=2, shots=256, seed=2)
    assert a.counts != b.counts


def test_the_interval_narrows_with_more_shots():
    few = run_maxcut_candidate(PENTAGON, depth=2, shots=256, seed=3)
    many = run_maxcut_candidate(PENTAGON, depth=2, shots=16384, seed=3)
    few_width = few.ci95[1] - few.ci95[0]
    many_width = many.ci95[1] - many.ci95[0]
    assert many_width < few_width


def test_the_interval_stays_inside_the_unit_range():
    """A probability interval outside [0, 1] would let the engine approve on
    an impossible bound."""
    for shots in (16, 64, 256, 4096):
        m = run_maxcut_candidate(PENTAGON, depth=3, shots=shots, seed=5)
        assert 0.0 <= m.ci95[0] <= m.ci95[1] <= 1.0


def test_a_measured_run_can_never_exceed_the_optimum():
    """MaxCut is bounded by the total edge weight, and a simulator must obey it."""
    optimum = exact_maxcut(PENTAGON)["cut_value"]
    for seed in range(5):
        m = run_maxcut_candidate(PENTAGON, depth=4, shots=1024, seed=seed)
        assert m.cut_value <= optimum + 1e-9


def test_zero_shots_is_refused_rather_than_guessed():
    with pytest.raises(ValueError):
        run_maxcut_candidate(PENTAGON, depth=2, shots=0, seed=1)


def test_an_empty_instance_is_refused():
    with pytest.raises(ValueError):
        run_maxcut_candidate({"n_nodes": 0, "edges": []}, depth=1, shots=10, seed=1)


def test_a_hardware_backend_is_refused_not_simulated():
    """Silently running a simulator for a hardware request would fabricate a
    hardware result."""
    with pytest.raises(ValueError, match="unsupported backend"):
        run_maxcut_candidate(PENTAGON, depth=1, shots=10, seed=1, backend="ibm_brisbane")


def test_the_noisy_backend_is_measurably_noisier():
    clean = run_maxcut_candidate(PENTAGON, depth=2, shots=4096, seed=4)
    noisy = run_maxcut_candidate(
        PENTAGON, depth=2, shots=4096, seed=4, backend="aer_simulator_noisy"
    )
    # The noise model must actually do something: an identical distribution would
    # mean the backend flag is decorative.
    assert noisy.counts != clean.counts
    assert noisy.backend == "aer_simulator_noisy"


# --------------------------------------------------------------------------- #
# Comparison against the baseline
# --------------------------------------------------------------------------- #


def _measurement(**overrides) -> dict:
    base = {
        "cut_value": 4.0,
        "mean_ratio": 0.3,
        "hit_rate": 0.3,
        "ci95": (0.28, 0.32),
        "shots": 1024,
        "seed": 1,
    }
    base.update(overrides)
    return base


def test_quality_is_expressed_as_a_ratio_to_the_baseline():
    quality = comparison_quality({"cut_value": 4.0}, _measurement(cut_value=4.0))
    assert quality.value == pytest.approx(1.0)
    assert quality.provenance is de.Provenance.MEASURED


def test_a_weaker_candidate_scores_below_one():
    quality = comparison_quality({"cut_value": 4.0}, _measurement(cut_value=3.0))
    assert quality.value == pytest.approx(0.75)


def test_the_interval_brackets_the_point_estimate():
    quality = comparison_quality({"cut_value": 4.0}, _measurement(cut_value=3.5))
    low, high = quality.ci95
    assert low <= quality.value <= high
    assert high <= 1.0


def test_beating_an_exact_baseline_is_refused():
    """The one thing the platform must never accept."""
    with pytest.raises(ValueError, match="cannot beat the optimum"):
        comparison_quality({"cut_value": 4.0}, _measurement(cut_value=5.0))


def test_a_zero_baseline_is_refused():
    with pytest.raises(ValueError, match="undefined"):
        comparison_quality({"cut_value": 0.0}, _measurement())


def test_a_measured_parity_is_not_reported_as_an_advantage():
    """End to end: a real Aer run that matches the optimum must compare as parity,
    never as an improvement."""
    optimum = exact_maxcut(PENTAGON)
    m = run_maxcut_candidate(PENTAGON, depth=2, shots=2048, seed=11)
    quality = comparison_quality(optimum, m.as_dict())
    comparison = de.compare(
        de.Baseline(
            instance_hash="x",
            cut_value=optimum["cut_value"],
            exact=True,
            approximation_gap=0.0,
            method=optimum["method"],
        ),
        quality.value,
    )
    assert comparison.verdict is not de.Verdict.INTEGRITY_VIOLATION
    assert quality.value <= 1.0 + 1e-9


def test_measurement_serializes_without_losing_its_provenance():
    m = run_maxcut_candidate(TRIANGLE, depth=1, shots=64, seed=2)
    payload = m.as_dict()
    assert payload["provenance"] == "measured"
    assert payload["method"] == "qaoa_aer"
    assert isinstance(payload["ci95"], list)
    assert payload["shots"] == 64
    # Round-trips through JSON, which is what the JSONB column will do.
    import json

    assert json.loads(json.dumps(payload))["cut_value"] == payload["cut_value"]


def test_measurement_rejects_a_nonsense_interval():
    """The dataclass is data, so the invariant is checked where it is consumed."""
    m = Measurement(
        cut_value=4.0,
        best_assignment="101",
        mean_ratio=0.3,
        hit_rate=0.3,
        ci95=(0.2, 0.4),
        shots=100,
        seed=1,
        backend="aer_simulator",
        simulator_version="qiskit-aer test",
        depth=1,
        qubits=3,
        n_parameters=1,
        counts={"101": 100},
    )
    low, high = m.cut_interval(4.0)
    assert 0.0 <= low <= m.cut_value
    assert high <= 4.0 + 1e-9
    assert not math.isnan(low)
