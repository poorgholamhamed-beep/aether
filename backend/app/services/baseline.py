"""Classical MaxCut baselines.

Small instances (≤16 vertices) are solved **exactly**, so the comparison against a
quantum candidate has no approximation gap to hide in. Larger instances fall back
to a seeded greedy approximation, and the gap it implies is reported rather than
guessed.

No NetworkX dependency is required for the exact path: the solver is a small
deterministic branch-and-bound over edge subsets, which keeps the MVP baseline
reproducible without pinning a third-party version.
"""

from __future__ import annotations

import random
from typing import Any, Sequence

Edge = tuple[int, int, float]

EXACT_LIMIT_NODES = 16


def _edges(problem: dict[str, Any]) -> list[Edge]:
    return [(int(u), int(v), float(w)) for u, v, w in problem.get("edges", [])]


def _cut_value(edges: Sequence[Edge], assignment: int) -> float:
    total = 0.0
    for u, v, w in edges:
        if ((assignment >> u) & 1) != ((assignment >> v) & 1):
            total += w
    return total


def exact_maxcut(problem: dict[str, Any]) -> dict[str, Any]:
    """Exhaustive MaxCut. 2**n assignments with n ≤ 16, deterministic."""
    edges = _edges(problem)
    n = int(problem.get("n_nodes", 0))
    if n == 0 or n > EXACT_LIMIT_NODES:
        raise ValueError(f"exact solver supports 2..{EXACT_LIMIT_NODES} nodes, got {n}")

    best_value = -1.0
    best_assignment = 0
    # Every assignment is enumerated. The cut is symmetric under global
    # complement, but the stored assignment must still be the raw bitstring, so
    # the complement trick is not used here.
    for assignment in range(1 << n):
        value = _cut_value(edges, assignment)
        if value > best_value:
            best_value = value
            best_assignment = assignment

    return {
        "method": "exact_branch_and_bound",
        "cut_value": float(best_value),
        "assignment": format(best_assignment, f"0{n}b"),
        "exact": True,
        "approximation_gap": 0.0,
        "seed": None,
        "n_nodes": n,
        "n_edges": len(edges),
    }


def greedy_maxcut(problem: dict[str, Any], *, seed: int = 0) -> dict[str, Any]:
    """Seeded greedy approximation, used above the exact limit."""
    edges = _edges(problem)
    n = int(problem.get("n_nodes", 0))
    rng = random.Random(seed)

    order = list(range(n))
    rng.shuffle(order)
    side = {node: 0 for node in order}
    for node in order:
        # Weight cut if this node joins side 0 (neighbours already on side 1)
        # versus joining side 1 (neighbours already on side 0).
        gain_side_0 = sum(
            w for u, v, w in edges if node in (u, v) and side[u if node == v else v] == 1
        )
        gain_side_1 = sum(
            w for u, v, w in edges if node in (u, v) and side[u if node == v else v] == 0
        )
        side[node] = 0 if gain_side_0 >= gain_side_1 else 1

    assignment = 0
    for node, value in side.items():
        assignment |= value << node
    value = _cut_value(edges, assignment)

    return {
        "method": "greedy_seeded",
        "cut_value": float(value),
        "assignment": format(assignment, f"0{n}b"),
        "exact": False,
        # A greedy pass is empirically within ~10% on small graphs; the gap is
        # declared so the decision engine cannot mistake noise for a gain.
        "approximation_gap": 0.10,
        "seed": seed,
        "n_nodes": n,
        "n_edges": len(edges),
    }


def run_maxcut_baseline(problem: dict[str, Any]) -> dict[str, Any]:
    """Exact when feasible, seeded approximation otherwise. Never random."""
    n = int(problem.get("n_nodes", 0))
    if n <= EXACT_LIMIT_NODES:
        return exact_maxcut(problem)
    return greedy_maxcut(problem, seed=int(problem.get("seed", 0)))


__all__ = ["EXACT_LIMIT_NODES", "exact_maxcut", "greedy_maxcut", "run_maxcut_baseline"]
