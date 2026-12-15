from __future__ import annotations

import json
import random

import pytest

from app.services.baseline import exact_maxcut
from app.services.evidence import digest
from app.services.quantum import Measurement
from app.workers.generate_training_data import (
    ACTION_GRID,
    DATASET_VERSION,
    REWARD_POLICY_VERSION,
    generate_dataset,
    make_synthetic_problem,
    write_dataset,
)


def _fake_simulator(
    problem: dict,
    *,
    depth: int,
    shots: int,
    seed: int,
    backend: str,
) -> Measurement:
    optimal = exact_maxcut(problem)["cut_value"]
    cut_value = optimal if depth == 2 else optimal * 0.5
    return Measurement(
        cut_value=cut_value,
        best_assignment="0" * int(problem["n_nodes"]),
        mean_ratio=cut_value / max(sum(edge[2] for edge in problem["edges"]), 1.0),
        hit_rate=0.5,
        ci95=(0.4, 0.6),
        shots=shots,
        seed=seed,
        backend=backend,
        simulator_version="fake-aer-test",
        depth=depth,
        qubits=int(problem["n_nodes"]),
        n_parameters=depth,
        counts={"0": shots},
    )


def test_synthetic_graph_generation_is_reproducible_and_respects_node_bound():
    first = make_synthetic_problem(random.Random(71), min_nodes=5, max_nodes=7)
    second = make_synthetic_problem(random.Random(71), min_nodes=5, max_nodes=7)

    assert first == second
    assert 5 <= first["n_nodes"] <= 7
    assert first["instance_hash"].startswith("sha256:")
    assert first["edges"]


def test_dataset_is_deterministic_tagged_synthetic_and_hash_verified():
    first = generate_dataset(instances=2, seed=4, min_nodes=4, max_nodes=5, simulator=_fake_simulator)
    second = generate_dataset(instances=2, seed=4, min_nodes=4, max_nodes=5, simulator=_fake_simulator)

    assert first == second
    assert first["dataset_version"] == DATASET_VERSION
    assert first["reward_policy"]["version"] == REWARD_POLICY_VERSION
    assert first["sample_count"] == 2 * len(ACTION_GRID)
    assert all(sample["source"] == "synthetic" for sample in first["samples"])
    assert first["dataset_hash"] == digest({k: v for k, v in first.items() if k != "dataset_hash"})
    assert all(sample["sample_id"].startswith("sha256:") for sample in first["samples"])


def test_dataset_resamples_duplicate_graphs_for_independent_holdout_instances():
    dataset = generate_dataset(instances=66, seed=73, simulator=_fake_simulator)
    instance_hashes = {sample["instance_hash"] for sample in dataset["samples"]}

    assert dataset["instance_count"] == 66
    assert len(instance_hashes) == 66


def test_reward_applies_fixed_large_penalty_for_constraint_violation():
    dataset = generate_dataset(instances=1, seed=9, min_nodes=4, max_nodes=4, simulator=_fake_simulator)

    low_quality = [sample for sample in dataset["samples"] if sample["action"]["depth"] == 1]
    high_quality = [sample for sample in dataset["samples"] if sample["action"]["depth"] == 2]

    assert low_quality
    assert all("MIN_QUALITY_VS_BASELINE" in s["reward_components"]["constraint_violations"] for s in low_quality)
    assert all(s["reward_components"]["constraint_violation_penalty"] == 10.0 for s in low_quality)
    assert all(not s["reward_components"]["constraint_violations"] for s in high_quality)
    assert all(s["reward"] > low_quality[0]["reward"] for s in high_quality)


def test_dataset_writer_emits_stable_json_and_round_trips(tmp_path):
    dataset = generate_dataset(instances=1, seed=11, min_nodes=4, max_nodes=4, simulator=_fake_simulator)
    output = tmp_path / "nested" / "dataset.json"

    write_dataset(dataset, output)
    first_bytes = output.read_bytes()
    write_dataset(dataset, output)

    assert output.read_bytes() == first_bytes
    assert first_bytes.endswith(b"\n")
    assert json.loads(first_bytes) == dataset


def test_generation_rejects_invalid_counts_and_graph_ranges():
    with pytest.raises(ValueError, match="at least 1"):
        generate_dataset(instances=0, seed=1, simulator=_fake_simulator)
    with pytest.raises(ValueError, match="2 <= min_nodes <= max_nodes <= 16"):
        generate_dataset(instances=1, seed=1, min_nodes=17, max_nodes=17, simulator=_fake_simulator)
