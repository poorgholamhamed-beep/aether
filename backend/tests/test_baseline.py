"""The classical baseline and the specification -> Evaluation bridge. No database."""

from __future__ import annotations

import itertools

import pytest

from app.services.baseline import exact_maxcut, greedy_maxcut, run_maxcut_baseline
from app.services.experiments import build_evaluation, instance_hash
from app.services.policies import PLATFORM_DEFAULT_CONSTRAINTS


def triangle() -> dict:
    return {
        "problem_class": "maxcut",
        "n_nodes": 3,
        "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    }


def brute_force_cut(problem: dict) -> float:
    n = problem["n_nodes"]
    best = 0.0
    for assignment in range(1 << n):
        total = sum(
            w
            for u, v, w in problem["edges"]
            if ((assignment >> u) & 1) != ((assignment >> v) & 1)
        )
        best = max(best, total)
    return best


def test_triangle_is_cut_completely():
    result = exact_maxcut(triangle())
    assert result["cut_value"] == 2.0
    assert result["exact"] is True
    assert result["approximation_gap"] == 0.0


@pytest.mark.parametrize("n", [4, 5, 6, 7])
def test_exact_matches_brute_force_on_random_graphs(n):
    import random

    rng = random.Random(n)
    edges = [
        [u, v, float(rng.randint(1, 5))]
        for u, v in itertools.combinations(range(n), 2)
        if rng.random() < 0.6
    ]
    problem = {"n_nodes": n, "edges": edges}
    assert exact_maxcut(problem)["cut_value"] == brute_force_cut(problem)


def test_exact_is_deterministic():
    problem = {"n_nodes": 8, "edges": [[i, (i + 1) % 8, 1.0] for i in range(8)]}
    assert exact_maxcut(problem) == exact_maxcut(problem)


def test_exact_refuses_oversized_instances():
    with pytest.raises(ValueError):
        exact_maxcut({"n_nodes": 17, "edges": []})


def test_greedy_is_seeded_and_reproducible():
    problem = {
        "n_nodes": 20,
        "edges": [[i, (i + 3) % 20, 1.0] for i in range(20)],
    }
    a = greedy_maxcut(problem, seed=7)
    b = greedy_maxcut(problem, seed=7)
    assert a == b
    assert a["exact"] is False
    assert a["approximation_gap"] > 0


def test_dispatcher_picks_exact_when_feasible():
    assert run_maxcut_baseline(triangle())["exact"] is True
    big = {"n_nodes": 18, "edges": [[i, (i + 1) % 18, 1.0] for i in range(18)]}
    assert run_maxcut_baseline(big)["exact"] is False


# --------------------------------------------------------------------------- #
# specification -> Evaluation
# --------------------------------------------------------------------------- #


def test_instance_hash_ignores_its_own_field():
    problem = triangle()
    first = instance_hash(problem)
    problem["instance_hash"] = first
    assert instance_hash(problem) == first


def test_instance_hash_is_order_independent():
    a = {"n_nodes": 3, "edges": [[0, 1, 1.0]]}
    b = {"edges": [[0, 1, 1.0]], "n_nodes": 3}
    assert instance_hash(a) == instance_hash(b)


def test_build_evaluation_uses_platform_defaults():
    problem = triangle()
    problem["instance_hash"] = instance_hash(problem)
    spec = {"problem": problem, "candidate": {"qubits": 3, "depth": 10, "shots": 512}}
    evaluation = build_evaluation(spec, exact_maxcut(problem))

    assert evaluation.constraints == PLATFORM_DEFAULT_CONSTRAINTS
    assert evaluation.candidate.instance_hash == problem["instance_hash"]
    assert evaluation.baseline.cut_value == 2.0
    assert evaluation.baseline.exact is True


def test_malformed_constraint_becomes_a_hard_failure():
    problem = triangle()
    problem["instance_hash"] = instance_hash(problem)
    spec = {
        "problem": problem,
        "candidate": {"qubits": 3, "depth": 10, "shots": 512},
        "constraints": [{"code": "BROKEN", "kind": "budget", "severity": "hard"}],
    }
    evaluation = build_evaluation(spec, exact_maxcut(problem))
    assert any(c.severity.value == "hard" for c in evaluation.constraints)


def test_estimates_keep_their_provenance():
    problem = triangle()
    problem["instance_hash"] = instance_hash(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "qubits": 3,
            "depth": 10,
            "shots": 512,
            "quality_estimate": {
                "value": 1.0,
                "provenance": "estimated",
                "ci95": [0.99, 1.01],
            },
        },
    }
    evaluation = build_evaluation(spec, exact_maxcut(problem))
    assert evaluation.quality is not None
    assert evaluation.quality.provenance.value == "estimated"
    assert evaluation.quality.ci95 == (0.99, 1.01)


def test_optimizer_multiplies_per_evaluation_cost_and_runtime_before_gating():
    problem = triangle()
    problem["instance_hash"] = instance_hash(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "qubits": 3, "depth": 1, "shots": 100,
            "optimizer": {"algorithm": "coordinate_pattern_search_v1", "max_evaluations": 4},
            "cost_estimate": {"value": 0.1, "provenance": "estimated", "ci95": [0.08, 0.12]},
            "runtime_estimate": {"value": 2.0, "provenance": "estimated", "ci95": [1.5, 2.5]},
            "cost_pessimistic": 0.15,
            "runtime_pessimistic": 3.0,
        },
    }
    evaluation = build_evaluation(spec, exact_maxcut(problem))
    assert evaluation.cost.value == pytest.approx(0.4)
    assert evaluation.cost.ci95 == pytest.approx((0.32, 0.48))
    assert evaluation.runtime.value == pytest.approx(8.0)
    assert evaluation.runtime.ci95 == pytest.approx((6.0, 10.0))
    assert evaluation.cost_pessimistic == pytest.approx(0.6)
    assert evaluation.runtime_pessimistic == pytest.approx(12.0)


@pytest.mark.parametrize("optimizer", [{}, {"algorithm": "coordinate_pattern_search_v1"}])
def test_optimizer_default_evaluation_cap_scales_estimates(optimizer):
    problem = triangle()
    problem["instance_hash"] = instance_hash(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "optimizer": optimizer,
            "cost_estimate": {"value": 0.1, "provenance": "estimated"},
            "runtime_estimate": {"value": 2.0, "provenance": "estimated"},
        },
    }

    evaluation = build_evaluation(spec, exact_maxcut(problem))

    assert evaluation.cost.value == pytest.approx(0.8)
    assert evaluation.runtime.value == pytest.approx(16.0)
