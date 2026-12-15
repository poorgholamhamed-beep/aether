from __future__ import annotations

import json

import pytest

from app.services.evidence import canonical_json, digest
from app.workers.generate_training_data import (
    ACTION_GRID,
    DATASET_VERSION,
    REWARD_POLICY,
    REWARD_POLICY_VERSION,
)
from app.workers.train_advisor import (
    _load_dataset,
    train_and_evaluate,
    write_model,
)


def _contextual_dataset(instance_count: int = 24) -> dict:
    samples = []
    for index in range(instance_count):
        nodes = 4 + (index % 12)
        density = 0.2 + 0.01 * (index % 8)
        features = {
            "graph_nodes": nodes,
            "edge_density": density,
            "mean_degree": (nodes - 1) * density,
            "degree_stddev": 0.4 + (index % 3) * 0.1,
            "max_cost_usd": 0.25,
            "max_runtime_seconds": 300.0,
            "min_quality_ratio": 0.95,
            "classical_baseline_score": nodes * 0.7,
        }
        instance_hash = digest({"synthetic_graph_index": index})
        for action in ACTION_GRID:
            small_graph = nodes < 10
            if action["depth"] == 1:
                reward = 0.6 if small_graph else 0.2
            else:
                reward = 0.2 if small_graph else 0.8
            core = {
                "source": "synthetic",
                "instance_hash": instance_hash,
                "state_features": features,
                "action": action,
                "reward": reward,
            }
            samples.append({"sample_id": digest(core), **core})

    dataset_core = {
        "dataset_version": DATASET_VERSION,
        "seed": 23,
        "instance_count": instance_count,
        "generator": "app.workers.generate_training_data",
        "reward_policy": REWARD_POLICY,
        "sample_count": len(samples),
        "samples": samples,
    }
    return {**dataset_core, "dataset_hash": digest(dataset_core)}


def _load_fixture(tmp_path, dataset: dict | None = None):
    dataset = dataset or _contextual_dataset()
    path = tmp_path / "synthetic.json"
    path.write_text(canonical_json(dataset), encoding="utf-8")
    return path, _load_dataset(path)


def test_contextual_candidate_is_reproducible_and_split_by_instance(tmp_path):
    _, (dataset, samples) = _load_fixture(tmp_path)

    first = train_and_evaluate(dataset, samples, seed=23, test_fraction=0.25, minimum_margin=0.01)
    second = train_and_evaluate(dataset, samples, seed=23, test_fraction=0.25, minimum_margin=0.01)

    assert first == second
    assert first["model_hash"] == digest({k: v for k, v in first.items() if k != "model_hash"})
    assert first["model_version"] == "linear-contextual-bandit-v1"
    assert first["training_data_hash"] == dataset["dataset_hash"]
    assert first["reward_policy_version"] == REWARD_POLICY_VERSION
    assert set(first["training_instance_hashes"]).isdisjoint(first["held_out_instance_hashes"])
    assert len(first["held_out_instance_hashes"]) == 6
    assert len(first["training_instance_hashes"]) == 18
    assert first["evaluation"]["held_out_instance_count"] == 6
    assert "historical_average_mean_reward" in first["evaluation"]
    assert "random_mean_reward" in first["evaluation"]
    assert first["evaluation"]["contextual_bandit_mean_reward"] > first["evaluation"]["historical_average_mean_reward"]
    assert first["held_out_performance_gate_passed"] is True
    assert first["activation_status"] == "inactive"
    assert first["regression_suite_status"] == "not_run"
    assert first["admin_approval_required"] is True
    assert "eligible_for_activation" not in first


def test_candidate_writer_is_canonical_and_hash_stable(tmp_path):
    _, (dataset, samples) = _load_fixture(tmp_path)
    model = train_and_evaluate(dataset, samples, seed=23)
    path = tmp_path / "nested" / "candidate.json"

    write_model(model, path)
    first = path.read_bytes()
    write_model(model, path)

    assert path.read_bytes() == first
    assert first.endswith(b"\n")
    assert json.loads(first) == model


def test_loader_rejects_dataset_tampering(tmp_path):
    dataset = _contextual_dataset()
    dataset["samples"][0]["reward"] += 0.1
    path = tmp_path / "tampered.json"
    path.write_text(canonical_json(dataset), encoding="utf-8")

    with pytest.raises(ValueError, match="dataset hash verification failed"):
        _load_dataset(path)


def test_loader_rejects_non_synthetic_samples(tmp_path):
    dataset = _contextual_dataset()
    row = dataset["samples"][0]
    row["source"] = "tenant"
    core = {key: value for key, value in row.items() if key != "sample_id"}
    row["sample_id"] = digest(core)
    dataset["dataset_hash"] = digest({key: value for key, value in dataset.items() if key != "dataset_hash"})
    path = tmp_path / "tenant.json"
    path.write_text(canonical_json(dataset), encoding="utf-8")

    with pytest.raises(ValueError, match="synthetic samples only"):
        _load_dataset(path)


def test_training_refuses_single_graph_instance(tmp_path):
    dataset = _contextual_dataset(instance_count=1)
    path = tmp_path / "one-graph.json"
    path.write_text(canonical_json(dataset), encoding="utf-8")
    loaded_dataset, samples = _load_dataset(path)

    with pytest.raises(ValueError, match="at least two distinct graph instances"):
        train_and_evaluate(loaded_dataset, samples, seed=3)
