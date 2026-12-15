"""Predeclared multi-seed offline evaluation for the inactive advisor candidate.

Run from backend/: python -m app.workers.evaluate_advisor_matrix --output ../artifacts/advisor-matrix
This is an explicit, offline-only command. It writes reports/artifacts and never
registers, activates, or exposes recommendations.
"""
from __future__ import annotations

import argparse
import json
import logging
from collections import defaultdict
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any, Mapping, Sequence

from app.services.advisor import FEATURE_KEYS
from app.services.evidence import canonical_json, digest
from app.workers import generate_training_data as generator
from app.workers.train_advisor import FEATURE_ORDER, FEATURE_SCALES, _load_dataset, train_and_evaluate

DATASET_SEEDS = (11, 23, 37, 53, 73)
SPLIT_SEEDS = (17, 29, 41)
INSTANCES = 120
HOLDOUT_FRACTION = 0.25
MINIMUM_MARGIN = 0.01
GRAPH_SIZE_BANDS = ((4, 5), (6, 7), (8, 8))
MINIMUM_MATRIX_PASS_RATE = 0.80


def frozen_policy() -> dict[str, Any]:
    """Return exact evaluation contract material; edits intentionally change hash."""
    return {
        "dataset_version": generator.DATASET_VERSION,
        "reward_policy": generator.REWARD_POLICY,
        "reward_policy_version": generator.REWARD_POLICY_VERSION,
        "feature_keys": sorted(FEATURE_KEYS),
        "feature_scales": FEATURE_SCALES,
        "feature_order": FEATURE_ORDER,
        "action_grid": list(generator.ACTION_GRID),
        "minimum_improvement_margin": MINIMUM_MARGIN,
        "minimum_matrix_pass_rate": MINIMUM_MATRIX_PASS_RATE,
        "test_fraction": HOLDOUT_FRACTION,
        "graph_size_bands_nodes": [list(band) for band in GRAPH_SIZE_BANDS],
    }


def _metrics(candidate: Mapping[str, Any], dataset: Mapping[str, Any], split_seed: int) -> dict[str, Any]:
    model = train_and_evaluate(dataset, dataset["samples"], seed=split_seed,
                               test_fraction=HOLDOUT_FRACTION, minimum_margin=MINIMUM_MARGIN)
    # Paired per-graph outcomes are computed here with the same fitted policy and
    # split using score rows emitted by the trainer's evaluation payload.
    ev = model["evaluation"]
    return {
        "dataset_seed": dataset["seed"], "split_seed": split_seed,
        "dataset_hash": dataset["dataset_hash"], "model_hash": model["model_hash"],
        "training_graph_hashes": model["training_instance_hashes"],
        "holdout_graph_hashes": model["held_out_instance_hashes"],
        "held_out_count": ev["held_out_instance_count"],
        "contextual_mean": ev["contextual_bandit_mean_reward"],
        "historical_mean": ev["historical_average_mean_reward"],
        "random_mean": ev["random_mean_reward"],
        "uplift_vs_historical": ev["improvement_over_historical_average"],
        "uplift_vs_random": ev["improvement_over_random"],
        "pass": ev["improvement_over_historical_average"] > MINIMUM_MARGIN,
        "activation_status": model["activation_status"],
        "admin_approval_required": model["admin_approval_required"],
        "paired_graph_scores": ev["paired_graph_scores"],
    }


def summarize_runs(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not runs:
        raise ValueError("at least one run is required")
    def spread(key: str) -> dict[str, float]:
        values = [float(run[key]) for run in runs]
        return {"mean": fmean(values), "population_stddev": pstdev(values),
                "minimum": min(values), "maximum": max(values)}
    return {
        "run_count": len(runs),
        "pass_count": sum(bool(run["pass"]) for run in runs),
        "pass_rate": sum(bool(run["pass"]) for run in runs) / len(runs),
        "uplift_vs_historical_spread": spread("uplift_vs_historical"),
        "uplift_vs_random_spread": spread("uplift_vs_random"),
        "contextual_mean_spread": spread("contextual_mean"),
        "graph_size_bands": {},
    }


def execute(output_dir: Path) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    policy = frozen_policy()
    policy_hash = digest(policy)
    runs: list[dict[str, Any]] = []
    datasets: dict[int, dict[str, Any]] = {}
    for dataset_seed in DATASET_SEEDS:
        path = output_dir / f"dataset-seed-{dataset_seed}.json"
        dataset = generator.generate_dataset(instances=INSTANCES, seed=dataset_seed)
        generator.write_dataset(dataset, path)
        verified, _ = _load_dataset(path)
        datasets[dataset_seed] = verified
        for split_seed in SPLIT_SEEDS:
            run = _metrics({}, verified, split_seed)
            run["dataset_path"] = path.name
            run["policy_hash"] = policy_hash
            runs.append(run)
            logging.getLogger(__name__).info("completed dataset_seed=%d split_seed=%d", dataset_seed, split_seed)
    summary = summarize_runs(runs)
    all_graphs = [score for run in runs for score in run["paired_graph_scores"]]
    bands: dict[str, Any] = {}
    for low, high in GRAPH_SIZE_BANDS:
        group = [row for row in all_graphs if low <= row["graph_nodes"] <= high]
        if group:
            bands[f"{low}-{high}"] = {
                "graph_count_across_splits": len(group),
                "mean_contextual_reward": fmean(row["contextual_reward"] for row in group),
                "mean_historical_reward": fmean(row["historical_reward"] for row in group),
                "mean_random_reward": fmean(row["random_reward"] for row in group),
                "mean_uplift_vs_historical": fmean(row["contextual_reward"] - row["historical_reward"] for row in group),
                "mean_uplift_vs_random": fmean(row["contextual_reward"] - row["random_reward"] for row in group),
            }
    summary["graph_size_bands"] = bands
    summary["matrix_gate_passed"] = (
        summary["pass_rate"] >= MINIMUM_MATRIX_PASS_RATE
        and summary["uplift_vs_historical_spread"]["mean"] > MINIMUM_MARGIN
        and summary["uplift_vs_random_spread"]["mean"] > 0.0
    )
    # Strict hash disjointness for every split; datasets are independently seeded
    # and also required to have no graph overlap across dataset seed groups.
    for run in runs:
        if set(run["training_graph_hashes"]) & set(run["holdout_graph_hashes"]):
            raise ValueError("training and holdout graph hashes overlap")
    hash_sets = [{row["instance_hash"] for row in d["samples"]} for d in datasets.values()]
    if any(hash_sets[i] & hash_sets[j] for i in range(len(hash_sets)) for j in range(i)):
        raise ValueError("dataset seed graph hashes overlap")
    report = {
        "evaluation": "aether-advisor-multi-seed-v1",
        "predeclared": {"dataset_seeds": list(DATASET_SEEDS), "split_seeds": list(SPLIT_SEEDS),
                        "graphs_per_dataset": INSTANCES, "holdout_fraction": HOLDOUT_FRACTION,
                        "minimum_uplift_vs_historical": MINIMUM_MARGIN,
                        "minimum_matrix_pass_rate": MINIMUM_MATRIX_PASS_RATE,
                        "graph_size_bands_nodes": [list(b) for b in GRAPH_SIZE_BANDS]},
        "policy": policy, "policy_hash": policy_hash,
        "source": {"generator": "app.workers.generate_training_data", "trainer": "app.workers.train_advisor",
                   "simulator": "Qiskit Aer via run_maxcut_candidate", "data": "synthetic MaxCut only"},
        "summary": summary, "runs": runs,
        "status": "evaluation_complete_candidate_still_inactive",
        "activation_status": "inactive", "human_approval_required": True,
        "notes": "No gate result activates a model. Synthetic reward is not measured quality, cost, runtime, or quantum advantage.",
    }
    (output_dir / "evaluation.json").write_text(canonical_json(report) + "\n", encoding="utf-8")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    execute(args.output)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
