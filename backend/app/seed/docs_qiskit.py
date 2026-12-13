"""The platform's shared documentation corpus.

These passages are the assistant's only ground truth. They are written in the
words of the API they describe, and they are versioned, because a Qiskit 1.x
answer must not be given with Qiskit 0.x code.

They are deliberately short and specific: a passage that says "QAOA optimises
angles" is unquotable, while one that names the call and its arguments is.
"""

from __future__ import annotations

QISKIT_VERSION = "2.x"

# (ordinal, text)
PASSAGES: list[tuple[int, str]] = [
    (
        0,
        "Qiskit is an open-source SDK for quantum computing. A program is written "
        "as a QuantumCircuit: the circuit holds quantum registers, classical "
        "registers and the gates applied to them. Building a circuit does not run "
        "it; a backend must execute it and return a result.",
    ),
    (
        1,
        "To build a circuit, import QuantumCircuit from qiskit. "
        "QuantumCircuit(n_qubits, n_clbits) allocates registers. Gate methods "
        "include h(), x(), cx(), rz(), rx() and measure(). measure(range(n), "
        "range(n)) copies each qubit into the matching classical bit.",
    ),
    (
        2,
        "To run a circuit on the Aer simulator, import AerSimulator from "
        "qiskit_aer, construct it with AerSimulator(), then call "
        "simulator.run(circuit, shots=1024, seed_simulator=7). The returned object "
        "is a job; result() blocks until it finishes, and get_counts() returns a "
        "dictionary mapping each measured bitstring to how many times it occurred.",
    ),
    (
        3,
        "A simulator result must be reproducible. Passing an explicit "
        "seed_simulator makes the shot distribution deterministic for the same "
        "circuit, so two runs can be compared. Without a seed, two runs of the "
        "same candidate differ and cannot be evidence of anything.",
    ),
    (
        4,
        "The QAOA ansatz alternates a problem unitary and a mixer. For MaxCut on a "
        "graph, each edge contributes a two-qubit phase: apply cx(u, v), then "
        "rz(2 * gamma * weight, v), then cx(u, v). The mixer applies rx(2 * beta) "
        "to every qubit. One layer is one (gamma, beta) pair; depth is the number "
        "of layers.",
    ),
    (
        5,
        "QAOA angles matter more than depth. A fixed schedule of angles is "
        "reproducible but is not optimised, and a poor schedule can score worse "
        "than random sampling. Reported QAOA results should state whether the "
        "angles were optimised or fixed, and by what rule.",
    ),
    (
        6,
        "Noise models change the result. A NoiseModel from qiskit_aer.noise can be "
        "attached with AerSimulator(noise_model=model). Aer ignores an error "
        "attached to a gate the circuit never uses, and ignores a noise model "
        "entirely under some simulation methods, so a noisy backend must be "
        "verified to differ from the ideal one before its results are trusted.",
    ),
    (
        7,
        "Hardware backends are not simulators. A result from a simulator must never "
        "be reported as hardware execution. Hardware submission requires "
        "credentials, a queue and calibration data, and its results carry noise "
        "that a simulator does not reproduce.",
    ),
    (
        8,
        "MaxCut asks for a partition of a graph's vertices into two sets that "
        "maximises the total weight of edges crossing between them. For n vertices "
        "there are 2**n assignments, so an exhaustive search is exact up to about "
        "16 vertices and becomes impractical beyond that.",
    ),
    (
        9,
        "A quantum result is only meaningful against a classical baseline on the "
        "same instance. Comparing a sampled cut value against a different instance, "
        "a different weight normalisation, or a baseline computed with a different "
        "method produces a number that looks like a gain and is not one.",
    ),
    (
        10,
        "Statistical uncertainty must be reported. With shots samples, the observed "
        "probability of sampling the best assignment has a 95% interval of roughly "
        "plus or minus 1.96 * sqrt(p * (1 - p) / shots). An interval that includes "
        "the baseline means the result does not demonstrate an improvement.",
    ),
    (
        11,
        "A claim of quantum advantage requires a measured result that beats the "
        "classical baseline beyond the baseline's own uncertainty. Against an exact "
        "baseline, no sampled result can beat the optimum; a report that claims "
        "otherwise indicates a defect in the comparison, not a discovery.",
    ),
    (
        12,
        "Provenance must be attached to every number. A value is measured if it "
        "came from an execution, estimated if it came from a model or a heuristic, "
        "and a prior if it came from earlier literature or a previous run. Mixing "
        "an estimate with a measurement in one comparison is the most common way a "
        "weak result is presented as a strong one.",
    ),
]
