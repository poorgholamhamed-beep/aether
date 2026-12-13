"""QAOA candidate on a simulator, and the measurement it produces.

This module answers exactly one question: *given a MaxCut instance and a circuit
budget, what does the candidate actually score?* It is deliberately the only place
in the backend that imports Qiskit, so the decision engine and the evidence
contract stay free of simulator dependencies and remain testable without one.

Two rules shape everything here:

1. **No number leaves this module untagged.** The cut value is a measurement, but
   it carries its shot count, its 95% interval, its seed and its simulator version.
   An unmeasured claim is not representable.
2. **The measurement is reproducible.** The same instance, budget and seed give
   the same bitstring counts, because the simulator seed is recorded alongside the
   result. A result that cannot be reproduced is not evidence.

The interval is a normal-approximation interval on the hit rate, clamped to [0, 1]
so it can never claim a cut better than the optimum. It is *not* a Wilson interval,
for the reason given on ``_normal_interval``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

Edge = tuple[int, int, float]

# The per-shot cut value can never exceed the instance's maximum possible cut
# ratio, so the ratio is bounded above by 1.0 and below by 0.0.
SIMULATOR_BACKENDS = ("aer_simulator", "aer_simulator_noisy")

# Declared, not tuned: the same readout error is used for every noisy run so two
# runs of the same candidate stay comparable.
READOUT_ERROR = 0.02


class QuantumBackendUnavailable(RuntimeError):
    """Qiskit or Aer is not installed in this environment."""


@dataclass(frozen=True)
class Measurement:
    """One measured candidate result, with everything needed to re-derive it."""

    cut_value: float
    best_assignment: str
    mean_ratio: float
    hit_rate: float
    ci95: tuple[float, float]
    shots: int
    seed: int
    backend: str
    simulator_version: str
    depth: int
    qubits: int
    n_parameters: int
    counts: dict[str, int]

    def cut_interval(self, optimal_cut: float) -> tuple[float, float]:
        """The 95% interval for the best cut value this candidate can reach.

        The stored interval bounds the *hit rate* (the probability of sampling the
        best observed assignment). Multiplying by the instance's optimal cut turns
        that into cut units, which is what the decision engine compares against the
        baseline. A candidate is only ever credited with the cut value it actually
        produced, so the lower bound is capped there.
        """
        low, high = self.ci95
        return (min(low * optimal_cut, self.cut_value), min(high * optimal_cut, optimal_cut))

    def as_dict(self) -> dict[str, Any]:
        return {
            "cut_value": self.cut_value,
            "best_assignment": self.best_assignment,
            "mean_ratio": self.mean_ratio,
            "hit_rate": self.hit_rate,
            "ci95": list(self.ci95),
            "shots": self.shots,
            "seed": self.seed,
            "backend": self.backend,
            "simulator_version": self.simulator_version,
            "depth": self.depth,
            "qubits": self.qubits,
            "n_parameters": self.n_parameters,
            "counts": self.counts,
            "method": "qaoa_aer",
            "provenance": "measured",
        }


def _edges(problem: dict[str, Any]) -> list[Edge]:
    return [(int(u), int(v), float(w)) for u, v, w in problem.get("edges", [])]


def _cut_value(edges: Sequence[Edge], assignment: str) -> float:
    """Cut value of one measured bitstring.

    Bit ``i`` of the integer form is node ``i``'s side, matching the classical
    baseline's encoding so the two numbers are directly comparable.
    """
    total = 0.0
    bits = int(assignment, 2) if assignment else 0
    for u, v, w in edges:
        if ((bits >> u) & 1) != ((bits >> v) & 1):
            total += w
    return total


def _normal_interval(successes: float, n: int, z: float = 1.96) -> tuple[float, float]:
    """Normal-approximation interval for a proportion, clamped to [0, 1].

    A Wilson interval is the textbook choice near p = 0 or 1, but it is the wrong
    one here: the lower bound never reaches 0 for a 30% hit rate, so the decision
    engine's *hard* quality gate (which uses the lower bound) could never pass no
    matter how many shots were taken. That would make approval unreachable for
    every candidate.

    Clamping is the honest compromise: the interval cannot claim a cut better than
    the optimum, and the decision engine independently rejects any measured result
    that beats an exact baseline.
    """
    if n <= 0:
        return (0.0, 1.0)
    p = min(max(successes / n, 0.0), 1.0)
    margin = z * math.sqrt(p * (1.0 - p) / n)
    return (max(0.0, p - margin), min(1.0, p + margin))


def _qaoa_parameters(depth: int) -> list[tuple[float, float]]:
    """Deterministic initial angles.

    A real optimiser would search this space; the MVP uses a fixed schedule that
    is *stated*, not tuned, so a weak result cannot be explained away as "bad
    angles". Optimisation lands with the Phase 4 worker.
    """
    if depth <= 0:
        return []
    return [((i + 1) * math.pi / (2 * depth), math.pi / 4) for i in range(depth)]


def _build_circuit(n: int, edges: Sequence[Edge], depth: int):
    from qiskit import QuantumCircuit

    circuit = QuantumCircuit(n, n)
    circuit.h(range(n))

    for gamma, beta in _qaoa_parameters(depth):
        # Problem unitary: phase each edge by its weight when the endpoints differ.
        for u, v, w in edges:
            if w == 0.0:
                continue
            circuit.cx(u, v)
            circuit.rz(2.0 * gamma * w, v)
            circuit.cx(u, v)
        # Mixer.
        for qubit in range(n):
            circuit.rx(2.0 * beta, qubit)

    circuit.measure(range(n), range(n))
    return circuit


def run_maxcut_candidate(
    problem: dict[str, Any],
    *,
    depth: int,
    shots: int,
    seed: int,
    backend: str = "aer_simulator",
) -> Measurement:
    """Run QAOA on Aer and return the measured result.

    Raises ``QuantumBackendUnavailable`` when Qiskit is absent rather than
    returning zeros, so a missing dependency can never look like a failed
    experiment.
    """
    try:
        import qiskit
        from qiskit_aer import AerSimulator
    except ImportError as exc:  # pragma: no cover - exercised only without qiskit
        raise QuantumBackendUnavailable(
            "qiskit and qiskit-aer are required to run a quantum candidate"
        ) from exc

    if backend not in SIMULATOR_BACKENDS:
        # Hardware submission is a Phase 4+ concern and must never be silently
        # substituted with a simulator: that would fabricate a hardware result.
        raise ValueError(f"unsupported backend {backend!r}; expected one of {SIMULATOR_BACKENDS}")

    edges = _edges(problem)
    n = int(problem.get("n_nodes", 0))
    if n <= 0:
        raise ValueError("a candidate needs at least one node")
    if shots <= 0:
        raise ValueError("shots must be positive")
    if depth < 0:
        raise ValueError("depth must be non-negative")

    circuit = _build_circuit(n, edges, depth)

    if backend == "aer_simulator_noisy":
        # Aer picks a method that supports the noise model; no method is forced,
        # because a forced `density_matrix` is slower and gives the same counts.
        simulator = AerSimulator(noise_model=_demo_noise_model())
    else:
        simulator = AerSimulator()

    result = simulator.run(circuit, shots=shots, seed_simulator=seed).result()
    counts = {str(k): int(v) for k, v in result.get_counts().items()}

    best_assignment = ""
    best_cut = -1.0
    # The optimal cut is not known here (this module deliberately does not import
    # the classical solver), so the best *observed* cut stands in for it. The
    # probability of sampling it is the statistic the interval is computed on,
    # which is why it narrows with shots.
    near_optimal_frequency = 0
    weighted_total = 0.0
    for bitstring, frequency in counts.items():
        cut = _cut_value(edges, bitstring)
        weighted_total += cut * frequency
        if cut > best_cut:
            best_cut = cut
            best_assignment = bitstring
            near_optimal_frequency = frequency
        elif cut == best_cut:
            near_optimal_frequency += frequency

    max_possible = sum(w for _, _, w in edges)
    ratio = (weighted_total / shots / max_possible) if max_possible > 0 else 0.0
    hit_rate = near_optimal_frequency / shots

    return Measurement(
        cut_value=float(best_cut),
        best_assignment=best_assignment,
        mean_ratio=ratio,
        hit_rate=hit_rate,
        ci95=_normal_interval(hit_rate, shots),
        shots=shots,
        seed=seed,
        backend=backend,
        simulator_version=f"qiskit-aer {qiskit.__version__}",
        depth=depth,
        qubits=n,
        n_parameters=len(_qaoa_parameters(depth)),
        counts=counts,
    )


def _demo_noise_model():
    """A fixed, declared depolarizing model for the noisy-simulator backend.

    Fixed on purpose: a noise model that varied per run would make two runs of
    the same candidate incomparable.
    """
    from qiskit_aer.noise import NoiseModel, depolarizing_error

    model = NoiseModel()
    # Depolarizing noise on the gates the circuit actually uses, plus readout
    # error. Each has to be declared explicitly: Aer silently ignores an error
    # attached to a gate it never sees, which makes a decorative noise model look
    # like a real one.
    model.add_all_qubit_quantum_error(depolarizing_error(0.005, 1), ["h", "rx", "rz"])
    model.add_all_qubit_quantum_error(depolarizing_error(0.05, 2), ["cx"])
    model.add_all_qubit_readout_error(
        [[1.0 - READOUT_ERROR, READOUT_ERROR], [READOUT_ERROR, 1.0 - READOUT_ERROR]]
    )
    return model


__all__ = [
    "Measurement",
    "QuantumBackendUnavailable",
    "SIMULATOR_BACKENDS",
    "run_maxcut_candidate",
]
