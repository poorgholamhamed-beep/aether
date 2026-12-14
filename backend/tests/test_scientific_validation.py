"""Scientific validation of Aether's experimental claims.

These tests are independent of the database and the web layer. They check the
properties a scientific reviewer would ask about:

* the classical baseline is actually optimal on small instances and the
  approximation is actually an approximation;
* a QAOA measurement is a faithful, reproducible measurement of the circuit's
  output distribution, with honest uncertainty;
* the decision engine enforces the documented contract: no approval without
  budget evidence, no user-loosened platform ceilings, no forged provenance,
  no invalid confidence intervals, no ambiguous verdicts;
* evidence digests cover everything they claim to cover;
* grounded assistant answers are verbatim quotations of their cited passages.

Tests marked ``xfail(strict=True)`` encode contract requirements that the current
implementation violates. Each carries a ``DEFECT-Sxx`` identifier used in
``docs/test-report.md``; the strict marker turns into a failure as soon as the
defect is fixed so the marker can be removed.
"""

from __future__ import annotations

import hashlib
import math
import random

import pytest

from app.services import decision_engine as de
from app.services.assistant import (
    AnswerKind,
    answer_extractively,
    answer_with_model,
    build_prompt,
    support,
    SYSTEM_PROMPT,
)
from app.services.baseline import exact_maxcut, greedy_maxcut, run_maxcut_baseline
from app.services.decision_engine import (
    Baseline,
    Candidate,
    Constraint,
    Estimate,
    Evaluation,
    Operator,
    Outcome,
    Provenance,
    ReasonCode,
    Severity,
    Verdict,
    compare,
    evaluate,
)
from app.services.evidence import (
    GENESIS,
    EvidenceError,
    IntegrityViolation,
    build_record,
    canonical_json,
    digest,
    verify_record,
)
from app.services.experiments import build_evaluation, instance_hash
from app.services.policies import PLATFORM_DEFAULT_CONSTRAINTS
from app.services.quantum import _normal_interval, run_maxcut_candidate
from app.services.retrieval import Corpus, Passage
from app.seed.docs_qiskit import PASSAGES

# --------------------------------------------------------------------------- #
# Fixtures and independent reference implementations
# --------------------------------------------------------------------------- #


def candidate(**over):
    base = dict(
        candidate_id="cand-1",
        instance_hash="sha256:" + "a" * 64,
        backend="aer_simulator",
        qubits=5,
        depth=2,
        shots=512,
    )
    base.update(over)
    return Candidate(**base)


def baseline(**over):
    base = dict(
        instance_hash="sha256:" + "a" * 64,
        cut_value=4.0,
        exact=True,
        approximation_gap=0.0,
        method="exact_bruteforce",
    )
    base.update(over)
    return Baseline(**base)


def evaluation(**over):
    base = dict(
        candidate=candidate(),
        baseline=baseline(),
        constraints=PLATFORM_DEFAULT_CONSTRAINTS,
        cost=Estimate(0.01, Provenance.ESTIMATED, ci95=(0.009, 0.011)),
        runtime=Estimate(1.0, Provenance.ESTIMATED, ci95=(0.9, 1.1)),
        quality=Estimate(1.0, Provenance.ESTIMATED, ci95=(0.996, 1.0)),
    )
    base.update(over)
    return Evaluation(**base)


def independent_cut(edges, bitstring: str) -> float:
    """Cut value from a bitstring, written independently of the service."""
    sides = [int(c) for c in bitstring]
    # Qiskit/Aether convention used throughout the project: rightmost bit is
    # qubit 0, so index from the right.
    total = 0.0
    for u, v, w in edges:
        bu = sides[len(sides) - 1 - u]
        bv = sides[len(sides) - 1 - v]
        if bu != bv:
            total += w
    return float(total)


def independent_brute_force(problem: dict) -> tuple[float, int]:
    n = problem["n_nodes"]
    edges = problem["edges"]
    best, best_assignment = -1.0, 0
    for assignment in range(1 << n):
        value = 0.0
        for u, v, w in edges:
            if ((assignment >> u) & 1) != ((assignment >> v) & 1):
                value += w
        if value > best:
            best, best_assignment = value, assignment
    return float(best), best_assignment


PENTAGON = {
    "n_nodes": 5,
    "edges": [(0, 1, 1.0), (1, 2, 1.0), (2, 3, 1.0), (3, 4, 1.0), (4, 0, 1.0)],
}


def section_fixture() -> dict:
    return {
        "specification": {"name": "triangle maxcut", "constraints": []},
        "instance": {"n_nodes": 3, "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]]},
        "baseline": {"cut_value": 2.0, "exact": True, "method": "exact_branch_and_bound"},
        "candidate": {"qubits": 3, "depth": 12, "shots": 4096},
        "decision": {"outcome": "APPROVED", "policy_version": "1.0"},
        "quantum_run": {"cut_value": 2.0, "shots": 4096},
        "comparison": {"verdict": "parity"},
        "environment": {
            "platform_version": "0.1.0",
            "python_version": "3.12.4",
            "qiskit_version": "2.6.3",
            "aer_version": "0.18.4",
            "simulator": "aer_simulator",
            "noise_model": "none",
            "git_commit": "test",
        },
    }


def evidence_record(**over):
    kwargs = dict(
        experiment_id="exp-1",
        tenant_id="tenant-1",
        created_at="2026-12-12T00:00:00Z",
        policy_version="1.0",
        sections=section_fixture(),
        parent_hash=GENESIS,
    )
    kwargs.update(over)
    return build_record(**kwargs)


def seeded_corpus() -> Corpus:
    return Corpus(
        passages=[
            Passage(source="doc", version="2.x", ordinal=i, content=text, score=0.0)
            for i, text in PASSAGES
        ]
    ).build()


# =========================================================================== #
# 1. Classical baseline: optimality and approximation quality
# =========================================================================== #


@pytest.mark.parametrize("n", [2, 3, 5, 7])
def test_exact_maxcut_equals_independent_brute_force_on_random_weighted_graphs(n):
    rng = random.Random(1000 + n)
    for _ in range(4):
        edges = [
            [u, v, float(rng.randint(1, 5))]
            for u in range(n)
            for v in range(u + 1, n)
            if rng.random() < 0.7
        ]
        problem = {"n_nodes": n, "edges": edges}
        expected, _ = independent_brute_force(problem)
        result = exact_maxcut(problem)
        assert result["cut_value"] == pytest.approx(expected)
        assert result["exact"] is True
        assert result["approximation_gap"] == 0.0
        assert len(result["assignment"]) == n
        assignment = int(result["assignment"], 2)
        assert ((assignment >> 0) >= 0)  # well-formed bitstring
        # Reported assignment must itself achieve the reported cut value.
        recomputed = sum(
            w for u, v, w in edges if ((assignment >> u) & 1) != ((assignment >> v) & 1)
        )
        assert recomputed == pytest.approx(result["cut_value"])


def test_exact_maxcut_saturates_a_bipartite_graph():
    """On a bipartite graph every edge can be cut, so optimum == total weight."""
    n = 8
    edges = [[i, (i + 1) % n, 2.0] for i in range(n)]
    problem = {"n_nodes": n, "edges": edges}
    result = exact_maxcut(problem)
    assert result["cut_value"] == pytest.approx(sum(w for _, _, w in edges))


def test_exact_maxcut_cut_value_is_invariant_under_edge_order():
    edges = [[0, 1, 2.0], [1, 2, 3.0], [2, 3, 1.0], [3, 0, 4.0], [0, 2, 1.5]]
    forward = exact_maxcut({"n_nodes": 4, "edges": edges})
    backward = exact_maxcut({"n_nodes": 4, "edges": list(reversed(edges))})
    assert forward["cut_value"] == pytest.approx(backward["cut_value"])


def test_greedy_cut_is_a_valid_cut_value_of_its_assignment():
    problem = {"n_nodes": 12, "edges": [[i, (i + 3) % 12, 1.0] for i in range(12)]}
    result = greedy_maxcut(problem, seed=7)
    assignment = int(result["assignment"], 2)
    recomputed = sum(
        w for u, v, w in problem["edges"] if ((assignment >> u) & 1) != ((assignment >> v) & 1)
    )
    assert recomputed == pytest.approx(result["cut_value"])
    assert result["exact"] is False
    assert result["approximation_gap"] > 0.0


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S01: greedy_maxcut compares neighbours' sides and then assigns the "
        "same side as the heavier neighbour bucket, which puts every node on side 0 "
        "and always returns cut_value 0.0 on a connected graph."
    ),
)
def test_greedy_produces_a_nontrivial_cut_on_a_connected_graph():
    """An approximation with a declared 10% gap must not return a zero cut."""
    result = greedy_maxcut(PENTAGON, seed=0)
    optimum = exact_maxcut(PENTAGON)["cut_value"]
    assert result["cut_value"] > 0.0
    assert result["cut_value"] >= 0.5 * optimum


def test_baseline_dispatcher_never_claims_exact_above_the_limit():
    big = {"n_nodes": 17, "edges": [[i, (i + 1) % 17, 1.0] for i in range(17)]}
    result = run_maxcut_baseline(big)
    assert result["exact"] is False
    assert result["cut_value"] <= sum(w for _, _, w in big["edges"])

# =========================================================================== #
# 2. QAOA simulator measurement: faithful aggregation and honest uncertainty
# =========================================================================== #


def test_measurement_summary_is_derived_correctly_from_the_counts_histogram():
    m = run_maxcut_candidate(PENTAGON, depth=2, shots=512, seed=7)
    n = PENTAGON["n_nodes"]

    assert sum(m.counts.values()) == 512
    assert all(len(bits) == n and set(bits) <= {"0", "1"} for bits in m.counts)
    assert m.best_assignment in m.counts

    cuts = {bits: independent_cut(PENTAGON["edges"], bits) for bits in m.counts}
    best = max(cuts.values())
    assert m.cut_value == pytest.approx(best)
    assert cuts[m.best_assignment] == pytest.approx(best)

    best_frequency = sum(freq for bits, freq in m.counts.items() if cuts[bits] == best)
    assert m.hit_rate == pytest.approx(best_frequency / 512)

    total_weight = sum(w for _, _, w in PENTAGON["edges"])
    weighted = sum(cuts[bits] * freq for bits, freq in m.counts.items())
    assert m.mean_ratio == pytest.approx(weighted / 512 / total_weight)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S03: run_maxcut_candidate passes hit_rate (a proportion in [0,1]) "
        "as `successes` to _normal_interval(successes, n), which divides by shots a "
        "second time. The reported 95% interval is near zero-width around 0 instead "
        "of a binomial interval around the hit rate."
    ),
)
def test_measured_ci95_is_the_binomial_normal_interval_for_the_observed_hit_rate():
    shots = 512
    m = run_maxcut_candidate(PENTAGON, depth=2, shots=shots, seed=7)
    p = m.hit_rate
    margin = 1.96 * math.sqrt(p * (1.0 - p) / shots)
    expected_low = max(0.0, p - margin)
    expected_high = min(1.0, p + margin)

    low, high = m.ci95
    assert low == pytest.approx(expected_low, abs=1e-3)
    assert high == pytest.approx(expected_high, abs=1e-3)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S04: the normal-approximation interval collapses to a zero-width "
        "point (1.0, 1.0) when every shot hits the best outcome, claiming exact "
        "certainty from a finite sample instead of a positive lower uncertainty."
    ),
)
def test_interval_does_not_claim_exact_certainty_at_the_empirical_boundary():
    low, high = _normal_interval(100, 100)
    assert 0.0 <= low < high <= 1.0
    assert low < 1.0


def test_measurement_never_exceeds_the_exact_optimum_and_marks_provenance():
    optimum = exact_maxcut(PENTAGON)["cut_value"]
    for seed in range(4):
        m = run_maxcut_candidate(PENTAGON, depth=2, shots=128, seed=seed)
        assert 0.0 <= m.cut_value <= optimum + 1e-9
        assert 0.0 <= m.mean_ratio <= 1.0 + 1e-9
        assert 0.0 <= m.hit_rate <= 1.0
        payload = m.as_dict()
        assert payload["provenance"] == "measured"
        assert payload["method"] == "qaoa_aer"

# =========================================================================== #
# 3. Decision engine contract
# =========================================================================== #


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S05: hard budget constraints return (None, None) when cost/runtime "
        "estimates are absent and are silently skipped. A candidate with no budget "
        "evidence is APPROVED and may queue a quantum job."
    ),
)
def test_approval_requires_cost_and_runtime_estimates():
    decision = evaluate(evaluation(cost=None, runtime=None))
    assert decision.outcome is not Outcome.APPROVED
    assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S08: build_evaluation replaces PLATFORM_DEFAULT_CONSTRAINTS whenever "
        "the spec supplies any constraint, so a user soft constraint removes the "
        "platform hard cost/runtime/quality ceilings and a $99 estimate is APPROVED."
    ),
)
def test_user_constraints_cannot_remove_platform_ceilings():
    problem = {
        "problem_class": "maxcut",
        "n_nodes": 3,
        "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    }
    problem["instance_hash"] = instance_hash(problem)
    baseline_result = exact_maxcut(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "qubits": 3,
            "depth": 2,
            "shots": 128,
            "cost_estimate": {"value": 99.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.1, "provenance": "estimated"},
            "quality_estimate": {
                "value": 1.0,
                "provenance": "estimated",
                "ci95": [0.995, 1.0],
            },
        },
        # A single user constraint must tighten, not replace, platform policy.
        "constraints": [
            {"code": "MAX_COST", "kind": "budget", "severity": "soft", "limit": 0.0001}
        ],
    }
    decision = evaluate(build_evaluation(spec, baseline_result))
    assert decision.outcome is Outcome.REJECTED
    assert ReasonCode.E_BUDGET_COST.value in decision.codes()
    assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S06: a pre-run quality estimate can be labelled provenance='measured'. "
        "The underpowered check only fires for ESTIMATED, so a wide interval "
        "[1.0, 1.2] is APPROVED as if it were a measurement."
    ),
)
def test_a_pre_run_estimate_cannot_forge_measured_provenance():
    problem = {
        "problem_class": "maxcut",
        "n_nodes": 3,
        "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    }
    problem["instance_hash"] = instance_hash(problem)
    baseline_result = exact_maxcut(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "qubits": 3,
            "depth": 2,
            "shots": 64,
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.1, "provenance": "estimated"},
            "quality_estimate": {
                "value": 1.1,
                "provenance": "measured",
                "ci95": [1.0, 1.2],
            },
        },
    }
    decision = evaluate(build_evaluation(spec, baseline_result))
    assert decision.outcome is not Outcome.APPROVED
    assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S07: Estimate does not validate that ci95[0] <= ci95[1]. An inverted "
        "interval yields a negative half-width (skipping the precision gate) and an "
        "optimistic lower bound, so the candidate is APPROVED."
    ),
)
def test_inverted_confidence_interval_is_refused():
    quality = Estimate(1.0, Provenance.ESTIMATED, ci95=(1.01, 0.99))
    try:
        decision = evaluate(evaluation(quality=quality))
    except ValueError:
        return
    assert decision.outcome is not Outcome.APPROVED
    assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S09: a constraint whose severity/operator cannot be parsed is "
        "converted into a kind='policy' constraint that _metric_value ignores, so it "
        "never fails and the candidate is APPROVED despite the malformed constraint."
    ),
)
def test_malformed_constraints_fail_closed_rather_than_becoming_inert():
    problem = {
        "problem_class": "maxcut",
        "n_nodes": 3,
        "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    }
    problem["instance_hash"] = instance_hash(problem)
    baseline_result = exact_maxcut(problem)
    spec = {
        "problem": problem,
        "candidate": {
            "qubits": 3,
            "depth": 2,
            "shots": 64,
            "cost_estimate": {"value": 0.0, "provenance": "estimated"},
            "runtime_estimate": {"value": 0.1, "provenance": "estimated"},
            "quality_estimate": {
                "value": 0.5,
                "provenance": "estimated",
                "ci95": [0.49, 0.51],
            },
        },
        "constraints": [
            {
                "code": "MIN_QUALITY_VS_BASELINE",
                "kind": "quality",
                "severity": "HARD",
                "limit": 0.98,
                "operator": "GE",
            }
        ],
    }
    decision = evaluate(build_evaluation(spec, baseline_result))
    assert decision.outcome is not Outcome.APPROVED
    assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S10: Candidate.structural_failures only checks upper ceilings. A "
        "negative depth and a zero qubit count pass structural validation and are "
        "APPROVED."
    ),
)
def test_nonsensical_candidate_dimensions_are_structurally_rejected():
    for bad in (candidate(depth=-1), candidate(qubits=0)):
        decision = evaluate(evaluation(candidate=bad))
        assert decision.outcome is Outcome.REJECTED
        assert decision.may_queue_quantum_job is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S11: compare() labels any gain below the approximation gap as "
        "'within_baseline_noise', including a 50% loss. A clearly worse result should "
        "be classical_better, not noise around the baseline."
    ),
)
def test_a_clearly_worse_result_against_an_approximate_baseline_is_classical_better():
    approx = Baseline(
        instance_hash="h",
        cut_value=10.0,
        exact=False,
        approximation_gap=0.10,
        method="greedy_seeded",
    )
    comparison = compare(approx, 0.5)
    assert comparison.verdict is Verdict.CLASSICAL_BETTER


def test_quality_gate_is_monotone_in_the_lower_confidence_bound():
    """Raising the lower bound of an estimated interval cannot turn approval off."""
    lows = [0.985, 0.99, 0.995, 0.999, 1.0]
    outcomes = []
    for low in lows:
        decision = evaluate(
            evaluation(
                quality=Estimate(1.0, Provenance.ESTIMATED, ci95=(low, 1.0))
            )
        )
        outcomes.append(decision.outcome)
    assert outcomes[0] is Outcome.APPROVED
    for later in outcomes[1:]:
        assert later is Outcome.APPROVED


def test_decision_explanation_is_deterministic_and_never_a_raw_template():
    decision = evaluate(evaluation(cost=Estimate(5.0, Provenance.ESTIMATED, ci95=(4.0, 6.0))))
    assert decision.outcome is Outcome.REJECTED
    for finding in decision.findings:
        assert "{" not in finding.message and "}" not in finding.message

# =========================================================================== #
# 4. Evidence integrity
# =========================================================================== #


def test_canonical_digest_matches_an_independent_reference_implementation():
    payload = {"z": 1, "a": "caf\u00e9", "m": [True, None, 1.5]}
    expected_json = '{"a":"caf\u00e9","m":[true,null,1.5],"z":1}'
    assert canonical_json(payload) == expected_json
    expected_digest = "sha256:" + hashlib.sha256(expected_json.encode("utf-8")).hexdigest()
    assert digest(payload) == expected_digest


@pytest.mark.parametrize(
    "field, value",
    [
        ("experiment_id", "exp-2"),
        ("tenant_id", "tenant-2"),
        ("created_at", "2026-12-13T00:00:00Z"),
        ("parent_hash", "sha256:" + "0" * 64),
        ("policy_version", "2.0"),
    ],
)
def test_tampering_with_manifest_metadata_is_detected(field, value):
    payload = evidence_record().to_dict()
    payload[field] = value
    with pytest.raises(IntegrityViolation):
        verify_record(payload)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S12: verify_record ignores payload['evidence_version'] and rebuilds "
        "the record with the hard-coded EVIDENCE_VERSION, so changing the version "
        "field does not invalidate the manifest hash."
    ),
)
def test_tampering_with_evidence_version_is_detected():
    payload = evidence_record().to_dict()
    payload["evidence_version"] = "999.0"
    with pytest.raises(IntegrityViolation):
        verify_record(payload)


def test_nested_key_order_does_not_change_record_hashes():
    sections_a = section_fixture()
    sections_b = section_fixture()
    sections_b["instance"] = {
        "edges": sections_b["instance"]["edges"],
        "n_nodes": sections_b["instance"]["n_nodes"],
    }
    sections_b["environment"] = {
        k: sections_b["environment"][k]
        for k in reversed(list(sections_b["environment"]))
    }
    a = evidence_record(sections=sections_a)
    b = evidence_record(sections=sections_b)
    assert a.content_hash == b.content_hash
    assert a.manifest_hash == b.manifest_hash


def test_set_ordering_is_irrelevant_but_element_change_is_not():
    assert digest({"s": {1, 2, 3}}) == digest({"s": {3, 2, 1}})
    assert digest({"s": {1, 2, 3}}) != digest({"s": {1, 2, 4}})
    with pytest.raises(EvidenceError):
        canonical_json({1: "non-string key"})


def test_instance_hash_changes_when_problem_content_changes_and_ignores_its_own_field():
    base = {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 1.0]]}
    other = {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 2.0]]}
    first = instance_hash(base)
    assert first != instance_hash(other)
    base["instance_hash"] = first
    assert instance_hash(base) == first


@pytest.mark.xfail(
    strict=True,
    reason=(
        "DEFECT-S02: DECISION_AND_EVIDENCE.md rule 7 requires unordered lists to be "
        "canonically sorted before hashing. Graph edge order is semantically "
        "meaningless, yet reversing edges produces a different instance_hash and a "
        "spurious E_INSTANCE_MISMATCH."
    ),
)
def test_instance_hash_is_invariant_under_edge_reordering():
    a = {"problem_class": "maxcut", "n_nodes": 3, "edges": [[0, 1, 1.0], [1, 2, 1.0]]}
    b = {"problem_class": "maxcut", "n_nodes": 3, "edges": [[1, 2, 1.0], [0, 1, 1.0]]}
    assert instance_hash(a) == instance_hash(b)

# =========================================================================== #
# 5. Grounded retrieval and assistant behaviour
# =========================================================================== #


def test_every_extractive_claim_is_a_verbatim_quotation_of_a_cited_passage():
    corpus = seeded_corpus()
    question = "How do I run a circuit on the Aer simulator with a seed?"
    answer = answer_extractively(question, corpus.search(question, limit=6))
    assert answer.kind == AnswerKind.GROUNDED
    by_key = {(p.source, p.version, p.ordinal): p for p in answer.passages}
    for claim in answer.claims:
        assert claim.sources
        quoted = " ".join(claim.text.rstrip(".").split())
        for source in claim.sources:
            key = (source["source"], source["version"], source["ordinal"])
            passage = by_key[key]
            normalized = " ".join(passage.content.split())
            assert quoted in normalized


def test_retrieval_scores_are_positive_descending_and_respect_limit():
    corpus = seeded_corpus()
    hits = corpus.search("simulator seed shots noise model", limit=3)
    assert 0 < len(hits) <= 3
    scores = [h.score for h in hits]
    assert all(s > 0 for s in scores)
    assert scores == sorted(scores, reverse=True)


class _StubMessage:
    def __init__(self, content):
        self.content = content


class _StubChoice:
    def __init__(self, content):
        self.message = _StubMessage(content)


class _StubCompletion:
    def __init__(self, content):
        self.choices = [_StubChoice(content)]


class _StubCompletions:
    def __init__(self, content):
        self._content = content

    def create(self, **kwargs):
        return _StubCompletion(self._content)


class _StubClient:
    def __init__(self, content):
        self.chat = type("Chat", (), {"completions": _StubCompletions(content)})()
        self._aether_model = "stub-model"


def test_model_citation_numbers_outside_the_supported_passages_are_dropped():
    corpus = seeded_corpus()
    question = "How do I seed the simulator?"
    passages = corpus.search("Aer simulator seed", limit=4)
    supported = support(question, passages)
    assert supported
    client = _StubClient("Use seed_simulator for reproducibility [1]. Trust me on this [9].")
    answer = answer_with_model(question, passages, client)

    assert len(answer.claims) == 1
    assert "Trust me" not in answer.claims[0].text
    assert "removed" in answer.note
    assert answer.claims[0].sources[0] == supported[0].citation()


def test_unsupported_question_never_calls_the_language_model():
    class _ExplodingCompletions:
        def create(self, **kwargs):
            raise AssertionError("model must not be called without supporting passages")

    class _ExplodingClient:
        chat = type("Chat", (), {"completions": _ExplodingCompletions()})()

    corpus = seeded_corpus()
    question = "What is the best pizza in Tehran?"
    answer = answer_with_model(question, corpus.search(question, limit=4), _ExplodingClient())
    assert answer.kind == AnswerKind.NOT_COVERED
    assert answer.claims == ()


def test_prompt_numbers_passages_and_states_the_grounding_rules():
    corpus = seeded_corpus()
    passages = corpus.search("Aer simulator seed", limit=2)
    prompt = build_prompt("How do I seed a simulator?", passages)
    assert "[1]" in prompt and "[2]" in prompt
    assert "How do I seed a simulator?" in prompt
    for phrase in ("Answer ONLY from", "Cite the passage number", "Never claim a quantum advantage"):
        assert phrase in SYSTEM_PROMPT
