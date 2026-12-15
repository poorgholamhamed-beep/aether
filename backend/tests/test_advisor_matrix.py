from __future__ import annotations

from app.services.evidence import digest
from app.workers.evaluate_advisor_matrix import (
    DATASET_SEEDS, GRAPH_SIZE_BANDS, HOLDOUT_FRACTION, INSTANCES, MINIMUM_MARGIN,
    MINIMUM_MATRIX_PASS_RATE, SPLIT_SEEDS, frozen_policy, summarize_runs,
)
from app.workers.train_advisor import _normalise_features
import pytest


def test_matrix_is_predeclared_and_policy_fingerprint_is_deterministic():
    assert DATASET_SEEDS == (11, 23, 37, 53, 73)
    assert SPLIT_SEEDS == (17, 29, 41)
    assert INSTANCES == 120
    assert HOLDOUT_FRACTION == 0.25
    assert MINIMUM_MARGIN == 0.01
    assert digest(frozen_policy()) == digest(frozen_policy())
    policy = frozen_policy()
    assert policy["action_grid"]
    assert set(policy["feature_keys"]) == set(policy["feature_order"])


def test_regression_summary_reports_paired_comparison_spread_and_pass_rate():
    runs = [
        {"uplift_vs_historical": 0.04, "uplift_vs_random": 0.10, "contextual_mean": 0.5, "pass": True},
        {"uplift_vs_historical": 0.02, "uplift_vs_random": 0.08, "contextual_mean": 0.4, "pass": True},
        {"uplift_vs_historical": -0.01, "uplift_vs_random": 0.03, "contextual_mean": 0.3, "pass": False},
    ]
    result = summarize_runs(runs)
    assert result["run_count"] == 3
    assert result["pass_count"] == 2
    assert result["pass_rate"] == pytest.approx(2 / 3)
    assert result["uplift_vs_historical_spread"]["minimum"] == -0.01
    assert result["uplift_vs_historical_spread"]["maximum"] == 0.04


def test_feature_validation_and_candidate_boundaries_remain_strict():
    with pytest.raises(ValueError, match="unsupported"):
        _normalise_features({"unsafe_text": 1.0})
    assert 0.0 < MINIMUM_MATRIX_PASS_RATE <= 1.0
    assert GRAPH_SIZE_BANDS == ((4, 5), (6, 7), (8, 8))
