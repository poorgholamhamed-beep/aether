"""Generate reproducible synthetic MaxCut samples for offline advisor training.

Run from ``backend/`` with::

    python -m app.workers.generate_training_data --instances 12 --seed 7 \
        --output ../artifacts/phase7-training.json

This worker uses synthetic graphs only. It never reads tenant data or writes to the
application database. Logs contain aggregate progress and identifiers, not state
feature vectors, graph details, or free text.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app.services.advisor import extract_state_features
from app.services.baseline import exact_maxcut
from app.services.evidence import canonical_json, digest
from app.services.experiments import instance_hash
from app.services.quantum import Measurement, run_maxcut_candidate

logger = logging.getLogger("aether.advisor.synthetic")
DATASET_VERSION = "aether-synthetic-training-v1"
REWARD_POLICY_VERSION = "maxcut-resource-proxy-v1"
DEFAULT_MIN_NODES = 4
DEFAULT_MAX_NODES = 8

# The offline grid deliberately stays within inexpensive, currently supported
# simulator settings. Optimizers and initial-angle strategies are not actions yet.
ACTION_GRID: tuple[dict[str, Any], ...] = (
    {"depth": 1, "shots": 256, "backend": "aer_simulator"},
    {"depth": 1, "shots": 1024, "backend": "aer_simulator"},
    {"depth": 2, "shots": 256, "backend": "aer_simulator"},
    {"depth": 2, "shots": 1024, "backend": "aer_simulator"},
)

REWARD_POLICY: dict[str, Any] = {
    "version": REWARD_POLICY_VERSION,
    "weights": {
        "quality_vs_baseline": 1.0,
        "normalized_cost_proxy": 0.05,
        "normalized_runtime_proxy": 0.05,
        "constraint_violation_penalty": 10.0,
    },
    "synthetic_action_budget": {
        "max_depth": 2,
        "max_shots": 1024,
        "max_cost_proxy": 1.0,
        "max_runtime_proxy": 1.0,
    },
    "normalization": {
        "cost_proxy": "depth*shots*edge_count / (2*1024*max_possible_edges)",
        "runtime_proxy": "depth*shots*(nodes+edges) / (2*1024*(16+120))",
    },
    "note": "Resource proxies are synthetic dimensionless penalties, not USD or seconds.",
}

DEFAULT_CONSTRAINTS: tuple[dict[str, Any], ...] = (
    {"code": "MAX_ESTIMATED_COST_USD", "kind": "budget", "limit": 0.25},
    {"code": "MAX_RUNTIME_SECONDS", "kind": "budget", "limit": 300.0},
    {"code": "MIN_QUALITY_VS_BASELINE", "kind": "quality", "limit": 0.98},
)

Simulator = Callable[..., Measurement]


def make_synthetic_problem(
    rng: random.Random,
    *,
    min_nodes: int = DEFAULT_MIN_NODES,
    max_nodes: int = DEFAULT_MAX_NODES,
) -> dict[str, Any]:
    """Create one small, connected-enough random weighted MaxCut graph."""
    if min_nodes < 2 or max_nodes > 16 or min_nodes > max_nodes:
        raise ValueError("node range must satisfy 2 <= min_nodes <= max_nodes <= 16")
    n_nodes = rng.randint(min_nodes, max_nodes)
    density = rng.uniform(0.25, 0.75)
    edges: list[list[float | int]] = []
    for u in range(n_nodes):
        for v in range(u + 1, n_nodes):
            if rng.random() < density:
                edges.append([u, v, rng.choice((1.0, 1.5, 2.0))])
    if not edges:
        # Every generated instance must have a positive classical baseline.
        edges.append([0, 1, 1.0])
    problem: dict[str, Any] = {
        "problem_class": "maxcut",
        "n_nodes": n_nodes,
        "edges": edges,
    }
    problem["instance_hash"] = instance_hash(problem)
    return problem


def _reward(
    *,
    quality_ratio: float,
    action: Mapping[str, Any],
    n_nodes: int,
    n_edges: int,
    quality_threshold: float,
) -> tuple[float, dict[str, Any]]:
    """Calculate the versioned offline reward and return its components."""
    if not math.isfinite(quality_ratio) or quality_ratio < 0:
        raise ValueError("quality_ratio must be finite and non-negative")
    depth = int(action["depth"])
    shots = int(action["shots"])
    if depth < 0 or shots <= 0:
        raise ValueError("depth and shots must be valid positive action values")

    max_possible_edges = max(n_nodes * (n_nodes - 1) / 2, 1)
    cost_proxy = (depth * shots * n_edges) / (2 * 1024 * max_possible_edges)
    runtime_proxy = (depth * shots * (n_nodes + n_edges)) / (2 * 1024 * (16 + 120))
    budget = REWARD_POLICY["synthetic_action_budget"]
    violations: list[str] = []
    if depth > budget["max_depth"]:
        violations.append("SYNTHETIC_MAX_DEPTH")
    if shots > budget["max_shots"]:
        violations.append("SYNTHETIC_MAX_SHOTS")
    if cost_proxy > budget["max_cost_proxy"]:
        violations.append("SYNTHETIC_COST_PROXY_BUDGET")
    if runtime_proxy > budget["max_runtime_proxy"]:
        violations.append("SYNTHETIC_RUNTIME_PROXY_BUDGET")
    if quality_ratio < quality_threshold:
        violations.append("MIN_QUALITY_VS_BASELINE")
    weights = REWARD_POLICY["weights"]
    penalty = weights["constraint_violation_penalty"] if violations else 0.0
    reward = (
        weights["quality_vs_baseline"] * quality_ratio
        - weights["normalized_cost_proxy"] * cost_proxy
        - weights["normalized_runtime_proxy"] * runtime_proxy
        - penalty
    )
    components = {
        "quality_vs_baseline": quality_ratio,
        "normalized_cost_proxy": cost_proxy,
        "normalized_runtime_proxy": runtime_proxy,
        "constraint_violation_penalty": penalty,
        "constraint_violations": violations,
    }
    return round(reward, 12), components


def generate_dataset(
    *,
    instances: int,
    seed: int,
    min_nodes: int = DEFAULT_MIN_NODES,
    max_nodes: int = DEFAULT_MAX_NODES,
    simulator: Simulator = run_maxcut_candidate,
) -> dict[str, Any]:
    """Generate a canonical, hash-addressed dataset without filesystem or DB I/O."""
    if instances < 1:
        raise ValueError("instances must be at least 1")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if min_nodes < 2 or max_nodes > 16 or min_nodes > max_nodes:
        raise ValueError("node range must satisfy 2 <= min_nodes <= max_nodes <= 16")

    rng = random.Random(seed)
    samples: list[dict[str, Any]] = []
    seen_instance_hashes: set[str] = set()
    duplicate_graph_retries = 0
    for instance_index in range(instances):
        for _ in range(1000):
            problem = make_synthetic_problem(rng, min_nodes=min_nodes, max_nodes=max_nodes)
            if problem["instance_hash"] not in seen_instance_hashes:
                seen_instance_hashes.add(problem["instance_hash"])
                break
            duplicate_graph_retries += 1
        else:
            raise ValueError("could not generate a unique graph instance after 1000 attempts")
        baseline = exact_maxcut(problem)
        features = extract_state_features(problem, DEFAULT_CONSTRAINTS, baseline)
        n_edges = len(problem["edges"])
        for action_index, action in enumerate(ACTION_GRID):
            run_seed = rng.randrange(0, 2**32)
            measurement = simulator(
                problem,
                depth=action["depth"],
                shots=action["shots"],
                seed=run_seed,
                backend=action["backend"],
            )
            if measurement.seed != run_seed:
                raise ValueError("simulator returned a result with a different seed")
            if measurement.shots != action["shots"]:
                raise ValueError("simulator returned a result with a different shot count")
            quality_ratio = measurement.cut_value / baseline["cut_value"]
            if quality_ratio > 1.0 + 1e-9:
                raise ValueError("synthetic QAOA result exceeded the exact MaxCut baseline")
            reward, reward_components = _reward(
                quality_ratio=quality_ratio,
                action=action,
                n_nodes=problem["n_nodes"],
                n_edges=n_edges,
                quality_threshold=features["min_quality_ratio"],
            )
            sample_core = {
                "source": "synthetic",
                "source_instance_index": instance_index,
                "action_index": action_index,
                "instance_hash": problem["instance_hash"],
                "problem": problem,
                "baseline": baseline,
                "state_features": features,
                "action": dict(action),
                "reward": reward,
                "reward_components": reward_components,
                "seed": run_seed,
                "measurement": {
                    "cut_value": measurement.cut_value,
                    "quality_ratio": quality_ratio,
                    "mean_ratio": measurement.mean_ratio,
                    "shots": measurement.shots,
                    "seed": measurement.seed,
                    "backend": measurement.backend,
                    "simulator_version": measurement.simulator_version,
                },
            }
            sample = {"sample_id": digest(sample_core), **sample_core}
            samples.append(sample)
        logger.info(
            "synthetic instance complete index=%d/%d sample_count=%d duplicate_graph_retries=%d",
            instance_index + 1,
            instances,
            len(samples),
            duplicate_graph_retries,
        )

    payload: dict[str, Any] = {
        "dataset_version": DATASET_VERSION,
        "seed": seed,
        "instance_count": instances,
        "sample_count": len(samples),
        "generator": "app.workers.generate_training_data",
        "reward_policy": REWARD_POLICY,
        "samples": samples,
    }
    payload["dataset_hash"] = digest(payload)
    return payload


def write_dataset(dataset: Mapping[str, Any], output_path: Path) -> None:
    """Atomically write canonical UTF-8 JSON with a trailing newline."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = canonical_json(dataset) + "\n"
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
    parser.add_argument("--instances", type=int, default=12, help="number of synthetic graphs")
    parser.add_argument("--seed", type=int, default=7, help="reproducible generator seed")
    parser.add_argument("--min-nodes", type=int, default=DEFAULT_MIN_NODES)
    parser.add_argument("--max-nodes", type=int, default=DEFAULT_MAX_NODES)
    parser.add_argument("--output", type=Path, required=True, help="dataset JSON output path")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("qiskit").setLevel(logging.WARNING)
    args = _parse_args(argv)
    logger.info(
        "starting synthetic dataset generation instances=%d seed=%d node_range=%d..%d",
        args.instances,
        args.seed,
        args.min_nodes,
        args.max_nodes,
    )
    try:
        dataset = generate_dataset(
            instances=args.instances,
            seed=args.seed,
            min_nodes=args.min_nodes,
            max_nodes=args.max_nodes,
        )
        write_dataset(dataset, args.output)
    except Exception:
        logger.exception("synthetic dataset generation failed")
        return 1
    logger.info(
        "synthetic dataset complete samples=%d dataset_hash=%s output=%s",
        dataset["sample_count"],
        dataset["dataset_hash"],
        args.output,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI wrapper
    raise SystemExit(main())
