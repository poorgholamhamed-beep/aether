"""Small, explicit retrieval benchmark over the real seeded Qiskit corpus.

Labels identify the single passage that directly answers each question. The
questions are curated paraphrases, not generated or randomly sampled examples;
changing labels or queries requires review rather than automatic tuning.
"""
from __future__ import annotations

# (query, directly relevant passage ordinal)
QUERIES: tuple[tuple[str, int], ...] = (
    ("How do I make measurement results repeat across separate executions?", 3),
    ("Which method accepts the program, shot count, and simulator random seed?", 2),
    ("What object allocates the quantum and classical wires?", 1),
    ("How does QAOA alternate the objective operation and mixing operation?", 4),
    ("Are the algorithm parameters learned or kept to a fixed schedule?", 5),
    ("What changes when Aer is configured with a physical error profile?", 6),
    ("Can simulator measurements be reported as data from actual quantum hardware?", 7),
    ("What classical reference must a measured result be compared against?", 9),
    ("How quickly does exhaustive graph partition search grow with vertices?", 8),
    ("Which uncertainty range should accompany sampled outcomes?", 10),
    ("Can a sampled result outperform the true optimum and establish advantage?", 11),
    ("What does provenance say about where each numerical result came from?", 12),
    ("How is a quantum program executed and its measurement histogram retrieved?", 2),
    ("What is the SDK object that stores gates before a backend runs them?", 0),
    ("Why can two unseeded repetitions not serve as comparable evidence?", 3),
    ("What information about gamma and beta settings should be reported?", 5),
    ("How can I attach noise to the Aer simulator?", 6),
    ("When does a confidence interval fail to show improvement over baseline?", 10),
    ("What invalidates an apparent gain when comparing experiments?", 9),
    ("How are graph vertex assignments enumerated for an exact MaxCut answer?", 8),
)
