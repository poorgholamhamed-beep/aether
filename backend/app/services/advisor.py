"""Advisory QAOA configuration selection.

The advisor is deliberately separate from the decision engine. Its output is a
candidate configuration only: it never supplies quality/cost/runtime evidence,
changes constraints, approves a run, or queues work. The first implementation is
a context-independent historical-average benchmark used for offline evaluation.

Only ``depth`` and ``shots`` are learned because those are the QAOA action fields
currently consumed by the runner. The backend is retained as a validated fixed
field; optimizer and initialization strategies are not supported until the runner
actually implements them.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass
from statistics import fmean, pstdev
from typing import Any, Iterable, Mapping

ADVISOR_VERSION = "historical-average-v1"
DEFAULT_ACTION: dict[str, Any] = {
    "depth": 1,
    "shots": 1024,
    "backend": "aer_simulator",
}
SUPPORTED_BACKENDS = frozenset({"aer_simulator", "aer_simulator_noisy"})
MAX_DEPTH = 4096
MAX_SHOTS = 65536
FEATURE_KEYS = frozenset(
    {
        "graph_nodes",
        "edge_density",
        "mean_degree",
        "degree_stddev",
        "max_cost_usd",
        "max_runtime_seconds",
        "min_quality_ratio",
        "classical_baseline_score",
    }
)


@dataclass(frozen=True)
class TrainingSample:
    """Feature-level training record; contains no names, code, or free text."""

    state_features: Mapping[str, float]
    action: Mapping[str, Any]
    reward: float


@dataclass(frozen=True)
class AdvisorSuggestion:
    """Reproducible candidate config plus the exact safe feature vector."""

    suggested_config: Mapping[str, Any]
    model_version: str
    feature_vector: Mapping[str, float]
    seed: int
    method: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "suggested_config": dict(self.suggested_config),
            "model_version": self.model_version,
            "feature_vector": dict(self.feature_vector),
            "seed": self.seed,
            "method": self.method,
        }


def _finite_number(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be a finite number")
    return result


def _constraint_limit(constraints: Iterable[Mapping[str, Any]], *tokens: str) -> float:
    """Return a constraint limit by stable code substring, or 0 when absent."""
    for constraint in constraints:
        code = str(constraint.get("code", "")).upper()
        if all(token in code for token in tokens):
            try:
                return _finite_number(constraint.get("limit"), name="constraint.limit")
            except ValueError:
                return 0.0
    return 0.0


def extract_state_features(
    problem: Mapping[str, Any],
    constraints: Iterable[Mapping[str, Any]],
    baseline: Mapping[str, Any],
) -> dict[str, float]:
    """Build a deterministic, allow-listed numeric feature vector.

    The function intentionally ignores experiment names, notes, code, identifiers,
    and all unrecognized keys. Edge density is the fraction of possible undirected
    edges present; degree statistics are unweighted graph structure features.
    """
    n = int(problem.get("n_nodes", 0))
    if n < 2 or n > 16:
        raise ValueError("advisor supports MaxCut graphs with 2..16 nodes")
    raw_edges = problem.get("edges", ())
    if not isinstance(raw_edges, (list, tuple)):
        raise ValueError("problem.edges must be a sequence")
    degrees = [0.0] * n
    unique_edges: set[tuple[int, int]] = set()
    for raw_edge in raw_edges:
        if not isinstance(raw_edge, (list, tuple)) or len(raw_edge) != 3:
            raise ValueError("each edge must be [u, v, weight]")
        u, v = int(raw_edge[0]), int(raw_edge[1])
        weight = _finite_number(raw_edge[2], name="edge weight")
        if u < 0 or v < 0 or u >= n or v >= n or u == v or weight <= 0:
            raise ValueError("invalid MaxCut edge")
        edge = (min(u, v), max(u, v))
        unique_edges.add(edge)
        degrees[u] += 1.0
        degrees[v] += 1.0

    degree_mean = fmean(degrees) if degrees else 0.0
    constraints = tuple(constraints)
    return {
        "graph_nodes": float(n),
        "edge_density": len(unique_edges) / (n * (n - 1) / 2),
        "mean_degree": degree_mean,
        "degree_stddev": pstdev(degrees) if len(degrees) > 1 else 0.0,
        "max_cost_usd": _constraint_limit(constraints, "COST"),
        "max_runtime_seconds": _constraint_limit(constraints, "RUNTIME"),
        "min_quality_ratio": _constraint_limit(constraints, "QUALITY"),
        "classical_baseline_score": _finite_number(
            baseline.get("cut_value", 0.0), name="baseline.cut_value"
        ),
    }


def _validated_action(action: Mapping[str, Any]) -> tuple[int, int, str]:
    """Validate only the configuration fields the current runner consumes."""
    depth = action.get("depth")
    shots = action.get("shots")
    backend = action.get("backend", DEFAULT_ACTION["backend"])
    if isinstance(depth, bool) or not isinstance(depth, int) or not 0 <= depth <= MAX_DEPTH:
        raise ValueError("action.depth must be an integer from 0 to 4096")
    if isinstance(shots, bool) or not isinstance(shots, int) or not 1 <= shots <= MAX_SHOTS:
        raise ValueError("action.shots must be an integer from 1 to 65536")
    if backend not in SUPPORTED_BACKENDS:
        raise ValueError("action.backend is not supported by the Aer runner")
    # Optimizer and initialization fields are intentionally not accepted: the
    # current runner ignores them, so training on them would be misleading.
    unsupported = set(action) - {"depth", "shots", "backend"}
    if unsupported:
        raise ValueError(f"unsupported action fields: {', '.join(sorted(unsupported))}")
    return depth, shots, str(backend)


class HistoricalAverageAdvisor:
    """Recommend the action with the greatest historical mean reward.

    All state features are returned for provenance, but this baseline deliberately
    ignores context. The seed only breaks exact reward ties and is also used as the
    candidate simulator seed, making repeated calls reproducible.
    """

    version = ADVISOR_VERSION

    def __init__(self, samples: Iterable[TrainingSample] = ()) -> None:
        grouped: dict[tuple[int, int, str], list[float]] = defaultdict(list)
        for sample in samples:
            reward = _finite_number(sample.reward, name="sample.reward")
            action = _validated_action(sample.action)
            grouped[action].append(reward)
        self._mean_reward = {action: fmean(rewards) for action, rewards in grouped.items()}

    def suggest(
        self,
        state_features: Mapping[str, Any],
        seed: int,
    ) -> AdvisorSuggestion:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("seed must be an integer")
        unknown_features = set(state_features) - FEATURE_KEYS
        if unknown_features:
            raise ValueError(
                f"unsupported feature fields: {', '.join(sorted(map(str, unknown_features)))}"
            )
        safe_features = {
            str(key): _finite_number(value, name=f"feature {key}")
            for key, value in sorted(state_features.items())
        }
        if self._mean_reward:
            best_reward = max(self._mean_reward.values())
            tied = sorted(action for action, reward in self._mean_reward.items() if reward == best_reward)
            depth, shots, backend = random.Random(seed).choice(tied)
            method = "historical_mean_reward"
        else:
            depth, shots, backend = _validated_action(DEFAULT_ACTION)
            method = "default_no_training_samples"

        config = {"depth": depth, "shots": shots, "backend": backend, "seed": seed}
        return AdvisorSuggestion(
            suggested_config=config,
            model_version=self.version,
            feature_vector=safe_features,
            seed=seed,
            method=method,
        )


__all__ = [
    "ADVISOR_VERSION",
    "AdvisorSuggestion",
    "HistoricalAverageAdvisor",
    "TrainingSample",
    "extract_state_features",
]
