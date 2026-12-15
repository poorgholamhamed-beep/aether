"""Train and evaluate an offline contextual-bandit candidate.

The trainer reads only hash-verified synthetic datasets, splits by graph instance,
fits one deterministic ridge reward model per supported action, and evaluates on
held-out instances against the context-free historical-average advisor and a
seeded random chooser. It writes a candidate artifact; it does not register or
activate a model and has no path into live experiment approval.

Run from ``backend/`` with::

    python -m app.workers.train_advisor \
        --input ../artifacts/phase7-training.json \
        --output ../artifacts/phase7-advisor-candidate.json --seed 23
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import tempfile
from collections import defaultdict
from pathlib import Path
from statistics import fmean
from typing import Any, Mapping, Sequence

from app.services.advisor import (
    FEATURE_KEYS,
    HistoricalAverageAdvisor,
    TrainingSample,
    _validated_action,
)
from app.services.evidence import canonical_json, digest
from app.workers.generate_training_data import (
    ACTION_GRID,
    DATASET_VERSION,
    REWARD_POLICY_VERSION,
)

logger = logging.getLogger("aether.advisor.train")
MODEL_VERSION = "linear-contextual-bandit-v1"
RIDGE_LAMBDA = 1e-3
FEATURE_ORDER = tuple(sorted(FEATURE_KEYS))
FEATURE_SCALES: dict[str, float] = {
    "graph_nodes": 16.0,
    "edge_density": 1.0,
    "mean_degree": 15.0,
    "degree_stddev": 15.0,
    "max_cost_usd": 0.25,
    "max_runtime_seconds": 300.0,
    "min_quality_ratio": 1.5,
    "classical_baseline_score": 240.0,
}


def _action_key(
    action: Mapping[str, Any], *, allow_seed: bool = False
) -> tuple[int, int, str]:
    if allow_seed and "seed" in action:
        seed = action["seed"]
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("suggestion seed must be an integer")
        action = {key: value for key, value in action.items() if key != "seed"}
    return _validated_action(action)


def _action_dict(action: tuple[int, int, str]) -> dict[str, Any]:
    return {"depth": action[0], "shots": action[1], "backend": action[2]}


def _normalise_features(features: Mapping[str, Any]) -> list[float]:
    unknown = set(features) - FEATURE_KEYS
    missing = FEATURE_KEYS - set(features)
    if unknown or missing:
        raise ValueError(
            "feature vector does not match the allow-list "
            f"(missing={sorted(missing)}, unsupported={sorted(map(str, unknown))})"
        )
    out = [1.0]
    for name in FEATURE_ORDER:
        value = features[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"feature {name} must be numeric")
        value = float(value)
        if not math.isfinite(value):
            raise ValueError(f"feature {name} must be finite")
        out.append(value / FEATURE_SCALES[name])
    return out


def _solve_linear_system(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Solve a small dense system with deterministic partial-pivot elimination."""
    n = len(vector)
    augmented = [list(row) + [vector[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: (abs(augmented[row][col]), -row))
        if abs(augmented[pivot][col]) < 1e-15:
            raise ValueError("singular ridge regression system")
        if pivot != col:
            augmented[col], augmented[pivot] = augmented[pivot], augmented[col]
        divisor = augmented[col][col]
        augmented[col] = [value / divisor for value in augmented[col]]
        for row in range(n):
            if row == col:
                continue
            factor = augmented[row][col]
            if factor:
                augmented[row] = [
                    current - factor * pivot_value
                    for current, pivot_value in zip(augmented[row], augmented[col])
                ]
    coefficients = [augmented[i][-1] for i in range(n)]
    if not all(math.isfinite(value) for value in coefficients):
        raise ValueError("non-finite coefficient in fitted advisor")
    return coefficients


def _fit_action_model(rows: list[tuple[list[float], float]]) -> list[float]:
    width = len(rows[0][0])
    gram = [[0.0] * width for _ in range(width)]
    target = [0.0] * width
    for features, reward in rows:
        for i, x_i in enumerate(features):
            target[i] += x_i * reward
            for j, x_j in enumerate(features):
                gram[i][j] += x_i * x_j
    for i in range(1, width):
        gram[i][i] += RIDGE_LAMBDA
    return _solve_linear_system(gram, target)


class LinearContextualBandit:
    """Greedy contextual bandit using one ridge expected-reward model per action."""

    def __init__(self, coefficients: Mapping[tuple[int, int, str], Sequence[float]]) -> None:
        if not coefficients:
            raise ValueError("at least one action model is required")
        self.version = MODEL_VERSION
        self._coefficients = {
            tuple(action): tuple(float(value) for value in values)
            for action, values in coefficients.items()
        }

    def predict(self, state_features: Mapping[str, Any]) -> dict[tuple[int, int, str], float]:
        vector = _normalise_features(state_features)
        predictions: dict[tuple[int, int, str], float] = {}
        for action, coefficients in self._coefficients.items():
            if len(coefficients) != len(vector):
                raise ValueError("coefficient width does not match the feature vector")
            score = sum(x * weight for x, weight in zip(vector, coefficients))
            if not math.isfinite(score):
                raise ValueError("non-finite predicted reward")
            predictions[action] = score
        return predictions

    def suggest(self, state_features: Mapping[str, Any], seed: int) -> dict[str, Any]:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        predictions = self.predict(state_features)
        best_score = max(predictions.values())
        tied = sorted(
            action
            for action, score in predictions.items()
            if math.isclose(score, best_score, rel_tol=0.0, abs_tol=1e-12)
        )
        action = random.Random(seed).choice(tied)
        return {
            "suggested_config": {**_action_dict(action), "seed": seed},
            "model_version": self.version,
            "feature_vector": dict(state_features),
            "seed": seed,
            "method": "linear_predicted_reward",
        }


def _load_dataset(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        dataset = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read training dataset: {exc}") from exc
    if not isinstance(dataset, dict) or dataset.get("dataset_version") != DATASET_VERSION:
        raise ValueError("unsupported synthetic dataset version")
    if dataset.get("generator") != "app.workers.generate_training_data":
        raise ValueError("training dataset generator is unsupported")
    expected_hash = dataset.get("dataset_hash")
    actual_hash = digest({key: value for key, value in dataset.items() if key != "dataset_hash"})
    if expected_hash != actual_hash:
        raise ValueError("training dataset hash verification failed")
    if dataset.get("reward_policy", {}).get("version") != REWARD_POLICY_VERSION:
        raise ValueError("training dataset reward policy version is unsupported")

    raw_samples = dataset.get("samples")
    if not isinstance(raw_samples, list) or not raw_samples:
        raise ValueError("training dataset contains no samples")
    if dataset.get("sample_count") != len(raw_samples):
        raise ValueError("training dataset sample count does not match its rows")
    seen_ids: set[str] = set()
    samples: list[dict[str, Any]] = []
    actions_by_instance: dict[str, set[tuple[int, int, str]]] = defaultdict(set)
    features_by_instance: dict[str, str] = {}
    expected_actions = {_action_key(action) for action in ACTION_GRID}
    for row in raw_samples:
        if not isinstance(row, dict) or row.get("source") != "synthetic":
            raise ValueError("this offline trainer accepts synthetic samples only")
        sample_id = row.get("sample_id")
        core = {key: value for key, value in row.items() if key != "sample_id"}
        if not isinstance(sample_id, str) or sample_id != digest(core) or sample_id in seen_ids:
            raise ValueError("training sample id is invalid or duplicated")
        seen_ids.add(sample_id)
        if not isinstance(row.get("instance_hash"), str) or not row["instance_hash"].startswith("sha256:"):
            raise ValueError("training sample has no valid instance hash")
        action = _action_key(row.get("action", {}))
        features = row.get("state_features", {})
        _normalise_features(features)
        instance = row["instance_hash"]
        if action in actions_by_instance[instance]:
            raise ValueError("training instance contains duplicate action rows")
        actions_by_instance[instance].add(action)
        feature_signature = canonical_json(features)
        if instance in features_by_instance and features_by_instance[instance] != feature_signature:
            raise ValueError("training instance has inconsistent state features")
        features_by_instance[instance] = feature_signature
        reward = row.get("reward")
        if isinstance(reward, bool) or not isinstance(reward, (int, float)) or not math.isfinite(reward):
            raise ValueError("training sample reward must be finite numeric data")
        samples.append(row)
    if dataset.get("instance_count") != len(actions_by_instance):
        raise ValueError("training dataset instance count does not match its rows")
    if any(actions != expected_actions for actions in actions_by_instance.values()):
        raise ValueError("each training instance must contain the complete supported action grid")
    return dataset, samples


def _split_instances(
    samples: Sequence[dict[str, Any]], *, seed: int, test_fraction: float
) -> tuple[set[str], set[str]]:
    if not 0.0 < test_fraction < 0.5:
        raise ValueError("test_fraction must be greater than 0 and less than 0.5")
    identifiers = sorted({row["instance_hash"] for row in samples})
    if len(identifiers) < 2:
        raise ValueError("at least two distinct graph instances are required for held-out evaluation")
    rng = random.Random(seed)
    rng.shuffle(identifiers)
    holdout_count = min(len(identifiers) - 1, max(1, round(len(identifiers) * test_fraction)))
    held_out = set(identifiers[:holdout_count])
    training = set(identifiers[holdout_count:])
    return training, held_out


def _fit_model(
    samples: Sequence[dict[str, Any]], training_instances: set[str]
) -> tuple[LinearContextualBandit, list[TrainingSample]]:
    rows_by_action: dict[tuple[int, int, str], list[tuple[list[float], float]]] = defaultdict(list)
    advisor_samples: list[TrainingSample] = []
    for row in samples:
        if row["instance_hash"] not in training_instances:
            continue
        action = _action_key(row["action"])
        features = row["state_features"]
        reward = float(row["reward"])
        rows_by_action[action].append((_normalise_features(features), reward))
        advisor_samples.append(TrainingSample(features, _action_dict(action), reward))
    coefficients = {
        action: _fit_action_model(rows)
        for action, rows in sorted(rows_by_action.items())
    }
    return LinearContextualBandit(coefficients), advisor_samples


def _evaluate(
    *,
    samples: Sequence[dict[str, Any]],
    held_out_instances: set[str],
    model: LinearContextualBandit,
    historical_advisor: HistoricalAverageAdvisor,
    seed: int,
) -> dict[str, Any]:
    rows_by_instance: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in samples:
        if row["instance_hash"] in held_out_instances:
            rows_by_instance[row["instance_hash"]].append(row)
    if set(rows_by_instance) != held_out_instances:
        raise ValueError("held-out split is missing one or more graph instances")

    contextual_scores: list[float] = []
    historical_scores: list[float] = []
    random_scores: list[float] = []
    contextual_counts: dict[tuple[int, int, str], int] = defaultdict(int)
    paired_graph_scores: list[dict[str, Any]] = []
    rng = random.Random(seed)
    action_set: set[tuple[int, int, str]] | None = None
    for index, instance_hash_value in enumerate(sorted(rows_by_instance)):
        group = rows_by_instance[instance_hash_value]
        features = group[0]["state_features"]
        rewards: dict[tuple[int, int, str], float] = {}
        for row in group:
            action = _action_key(row["action"])
            if action in rewards:
                raise ValueError("held-out instance contains duplicate action rows")
            rewards[action] = float(row["reward"])
        if action_set is None:
            action_set = set(rewards)
        elif action_set != set(rewards):
            raise ValueError("all held-out instances must have the same complete action set")

        sub_seed = seed + index
        contextual_action = _action_key(
            model.suggest(features, sub_seed)["suggested_config"], allow_seed=True
        )
        historical_action = _action_key(
            historical_advisor.suggest(features, sub_seed).suggested_config,
            allow_seed=True,
        )
        random_action = rng.choice(sorted(rewards))
        contextual_scores.append(rewards[contextual_action])
        historical_scores.append(rewards[historical_action])
        random_scores.append(rewards[random_action])
        paired_graph_scores.append({
            "instance_hash": instance_hash_value,
            "graph_nodes": int(features["graph_nodes"]),
            "contextual_reward": rewards[contextual_action],
            "historical_reward": rewards[historical_action],
            "random_reward": rewards[random_action],
        })
        contextual_counts[contextual_action] += 1

    contextual_mean = fmean(contextual_scores)
    historical_mean = fmean(historical_scores)
    random_mean = fmean(random_scores)
    return {
        "held_out_instance_count": len(contextual_scores),
        "contextual_bandit_mean_reward": contextual_mean,
        "historical_average_mean_reward": historical_mean,
        "random_mean_reward": random_mean,
        "improvement_over_historical_average": contextual_mean - historical_mean,
        "improvement_over_random": contextual_mean - random_mean,
        "contextual_bandit_wins": sum(a > b for a, b in zip(contextual_scores, historical_scores)),
        "historical_average_wins": sum(a > b for a, b in zip(historical_scores, contextual_scores)),
        "ties_vs_historical_average": sum(a == b for a, b in zip(contextual_scores, historical_scores)),
        "paired_graph_scores": paired_graph_scores,
        "contextual_action_counts": [
            {**_action_dict(action), "count": count}
            for action, count in sorted(contextual_counts.items())
        ],
    }


def train_and_evaluate(
    dataset: Mapping[str, Any],
    samples: Sequence[dict[str, Any]],
    *,
    seed: int,
    test_fraction: float = 0.25,
    minimum_margin: float = 0.01,
) -> dict[str, Any]:
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if not math.isfinite(minimum_margin) or minimum_margin < 0:
        raise ValueError("minimum_margin must be finite and non-negative")
    training_instances, held_out_instances = _split_instances(
        samples, seed=seed, test_fraction=test_fraction
    )
    model, advisor_samples = _fit_model(samples, training_instances)
    historical_advisor = HistoricalAverageAdvisor(advisor_samples)
    metrics = _evaluate(
        samples=samples,
        held_out_instances=held_out_instances,
        model=model,
        historical_advisor=historical_advisor,
        seed=seed,
    )
    improvement = metrics["improvement_over_historical_average"]
    gate_passed = improvement > minimum_margin
    model_payload: dict[str, Any] = {
        "model_version": MODEL_VERSION,
        "algorithm": "per-action ridge regression with greedy expected-reward selection",
        "status": "candidate",
        "activation_status": "inactive",
        "held_out_performance_gate_passed": gate_passed,
        "regression_suite_status": "not_run",
        "admin_approval_required": True,
        "minimum_improvement_margin": minimum_margin,
        "training_data_hash": dataset["dataset_hash"],
        "reward_policy_version": REWARD_POLICY_VERSION,
        "training_seed": seed,
        "test_fraction": test_fraction,
        "ridge_lambda": RIDGE_LAMBDA,
        "feature_order": list(FEATURE_ORDER),
        "training_instance_hashes": sorted(training_instances),
        "held_out_instance_hashes": sorted(held_out_instances),
        "coefficients": [
            {"action": _action_dict(action), "weights": list(coefficients)}
            for action, coefficients in sorted(model._coefficients.items())
        ],
        "evaluation": metrics,
    }
    model_payload["model_hash"] = digest(model_payload)
    return model_payload


def write_model(model: Mapping[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = canonical_json(model) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=f".{output_path.name}.", dir=output_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            file.write(serialized)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, output_path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="synthetic dataset JSON")
    parser.add_argument("--output", type=Path, required=True, help="model candidate JSON")
    parser.add_argument("--seed", type=int, default=23, help="split and evaluation seed")
    parser.add_argument("--test-fraction", type=float, default=0.25)
    parser.add_argument("--minimum-margin", type=float, default=0.01)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    args = _parse_args(argv)
    logger.info("starting offline advisor training seed=%d test_fraction=%.3f", args.seed, args.test_fraction)
    try:
        dataset, samples = _load_dataset(args.input)
        model = train_and_evaluate(
            dataset,
            samples,
            seed=args.seed,
            test_fraction=args.test_fraction,
            minimum_margin=args.minimum_margin,
        )
        write_model(model, args.output)
    except Exception:
        logger.exception("offline advisor training or evaluation failed")
        return 1

    metrics = model["evaluation"]
    if model["held_out_performance_gate_passed"]:
        logger.info(
            "offline held-out performance gate passed; candidate remains inactive pending regression suite and approval model_hash=%s improvement=%.6f baseline=%.6f random=%.6f held_out=%d",
            model["model_hash"],
            metrics["improvement_over_historical_average"],
            metrics["historical_average_mean_reward"],
            metrics["random_mean_reward"],
            metrics["held_out_instance_count"],
        )
    else:
        logger.warning(
            "offline candidate did not clear held-out gate model_hash=%s improvement=%.6f required=%.6f held_out=%d; candidate remains inactive",
            model["model_hash"],
            metrics["improvement_over_historical_average"],
            model["minimum_improvement_margin"],
            metrics["held_out_instance_count"],
        )
    logger.info("offline model candidate written output=%s", args.output)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI wrapper
    raise SystemExit(main())
