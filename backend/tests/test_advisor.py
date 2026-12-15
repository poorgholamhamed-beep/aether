from __future__ import annotations

import pytest

from app.services.advisor import (
    DEFAULT_ACTION,
    HistoricalAverageAdvisor,
    TrainingSample,
    extract_state_features,
)
from app.services.advisor_shadow import SHADOW_PROVENANCE, evaluate_shadow


def _state() -> dict[str, float]:
    return {
        "graph_nodes": 5.0,
        "edge_density": 0.5,
        "mean_degree": 2.0,
        "degree_stddev": 0.0,
        "max_cost_usd": 0.05,
        "max_runtime_seconds": 120.0,
        "min_quality_ratio": 0.98,
        "classical_baseline_score": 4.0,
    }


def test_no_history_returns_default_candidate_config_without_approval_evidence():
    suggestion = HistoricalAverageAdvisor().suggest(_state(), seed=17).as_dict()

    assert suggestion["suggested_config"] == {**DEFAULT_ACTION, "seed": 17}
    assert suggestion["model_version"] == "historical-average-v1"
    assert suggestion["method"] == "default_no_training_samples"
    assert "quality_estimate" not in suggestion["suggested_config"]
    assert "cost_estimate" not in suggestion["suggested_config"]
    assert "constraints" not in suggestion


def test_identical_state_seed_and_version_produce_identical_suggestion():
    samples = [
        TrainingSample(_state(), {"depth": 1, "shots": 512}, 0.4),
        TrainingSample(_state(), {"depth": 2, "shots": 1024}, 0.4),
    ]
    advisor = HistoricalAverageAdvisor(samples)

    first = advisor.suggest(_state(), seed=123).as_dict()
    second = advisor.suggest(_state(), seed=123).as_dict()

    assert first == second
    assert first["suggested_config"]["seed"] == 123


def test_historical_average_recommends_action_with_highest_mean_reward():
    samples = [
        TrainingSample(_state(), {"depth": 1, "shots": 512}, 0.1),
        TrainingSample(_state(), {"depth": 1, "shots": 512}, 0.3),
        TrainingSample(_state(), {"depth": 2, "shots": 1024}, 0.5),
        TrainingSample(_state(), {"depth": 2, "shots": 1024}, 0.7),
        # One high outlier does not beat the best average.
        TrainingSample(_state(), {"depth": 3, "shots": 2048}, 0.9),
        TrainingSample(_state(), {"depth": 3, "shots": 2048}, 0.0),
    ]

    result = HistoricalAverageAdvisor(samples).suggest(_state(), seed=9)

    assert result.suggested_config["depth"] == 2
    assert result.suggested_config["shots"] == 1024
    assert result.method == "historical_mean_reward"


def test_advisor_refuses_action_dimensions_the_runner_does_not_support():
    with pytest.raises(ValueError, match="unsupported action fields"):
        HistoricalAverageAdvisor(
            [TrainingSample(_state(), {"depth": 1, "shots": 512, "optimizer": "adam"}, 0.5)]
        )


def test_advisor_refuses_out_of_bounds_action():
    with pytest.raises(ValueError, match="action.shots"):
        HistoricalAverageAdvisor([TrainingSample(_state(), {"depth": 1, "shots": 0}, 0.5)])


def test_feature_extraction_is_numeric_allow_list_and_deterministic():
    problem = {
        "n_nodes": 4,
        "edges": [[0, 1, 1.0], [1, 2, 2.0], [2, 3, 1.0]],
        "name": "must not enter training features",
        "notes": "free text must not enter training features",
    }
    constraints = [
        {"code": "MAX_ESTIMATED_COST_USD", "limit": 0.03},
        {"code": "MAX_RUNTIME_SECONDS", "limit": 60},
        {"code": "MIN_QUALITY_VS_BASELINE", "limit": 0.95},
    ]
    baseline = {"cut_value": 3.0, "method": "exact", "private_metadata": "ignore"}

    features = extract_state_features(problem, constraints, baseline)

    assert features == {
        "graph_nodes": 4.0,
        "edge_density": 0.5,
        "mean_degree": 1.5,
        "degree_stddev": 0.5,
        "max_cost_usd": 0.03,
        "max_runtime_seconds": 60.0,
        "min_quality_ratio": 0.95,
        "classical_baseline_score": 3.0,
    }
    assert all(isinstance(value, float) for value in features.values())
    assert "name" not in features and "notes" not in features


def test_suggestion_refuses_unapproved_feature_keys_such_as_free_text():
    features = {**_state(), "experiment_notes": 5.0}
    with pytest.raises(ValueError, match="unsupported feature fields"):
        HistoricalAverageAdvisor().suggest(features, seed=1)


def test_feature_extraction_rejects_invalid_graphs_and_non_finite_values():
    with pytest.raises(ValueError, match="2..16 nodes"):
        extract_state_features({"n_nodes": 17, "edges": []}, [], {})
    with pytest.raises(ValueError, match="finite number"):
        extract_state_features(
            {"n_nodes": 2, "edges": [[0, 1, float("nan")]]}, [], {"cut_value": 1}
        )


def test_seed_must_be_an_integer_not_a_boolean():
    with pytest.raises(ValueError, match="seed must be an integer"):
        HistoricalAverageAdvisor().suggest(_state(), seed=True)


def test_shadow_defaults_disabled_and_operator_kill_switch(monkeypatch):
    advisor = HistoricalAverageAdvisor()
    monkeypatch.delenv("AETHER_ADVISOR_SHADOW_ENABLED", raising=False)
    assert evaluate_shadow(advisor, _state(), 1) is None
    monkeypatch.setenv("AETHER_ADVISOR_SHADOW_ENABLED", "true")
    assert evaluate_shadow(advisor, _state(), 1) is not None
    monkeypatch.setenv("AETHER_ADVISOR_SHADOW_ENABLED", "false")
    assert evaluate_shadow(advisor, _state(), 1) is None


def test_shadow_is_separate_provenance_and_cannot_mutate_domain_state(monkeypatch):
    monkeypatch.setenv("AETHER_ADVISOR_SHADOW_ENABLED", "1")
    domain_state = {
        "experiment": {"status": "draft", "config": {"depth": 1}},
        "decision": {"status": "pending"}, "evidence": [],
        "budget": {"remaining": 10}, "jobs": [],
    }
    before = repr(domain_state)
    result = evaluate_shadow(HistoricalAverageAdvisor(), _state(), 71)
    assert result is not None
    record = result.as_dict()
    assert record["provenance"] == SHADOW_PROVENANCE
    assert record["suggestion"]["seed"] == 71
    assert repr(domain_state) == before
    assert not set(record) & set(domain_state)
