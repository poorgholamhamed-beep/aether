"""Retrieval and grounded answering.

These tests encode the two properties the assistant must never lose: it answers
from retrieved passages, and it says "I do not know" rather than guessing. Both
are checked against the real seeded corpus, because a ranker tuned on toy strings
proves nothing about the corpus it will actually run on.
"""

from __future__ import annotations

import pytest

from app.services.assistant import (
    AnswerKind,
    answer,
    answer_extractively,
    answer_with_model,
    build_prompt,
    coverage,
    support,
)
from app.services.retrieval import Corpus, Passage, tokenize
from app.seed.docs_qiskit import PASSAGES


def _corpus() -> Corpus:
    return Corpus(
        passages=[
            Passage(source="doc", version="2.x", ordinal=i, content=text, score=0.0)
            for i, text in PASSAGES
        ]
    ).build()


# --------------------------------------------------------------------------- #
# Tokenizing and ranking
# --------------------------------------------------------------------------- #


def test_tokenize_drops_stopwords_and_keeps_identifiers():
    tokens = tokenize("How do I run AerSimulator with seed_simulator?")
    assert "aersimulator" in tokens
    assert "seed_simulator" in tokens
    assert "the" not in tokens and "how" not in tokens


def test_ranking_puts_the_right_passage_first():
    hits = _corpus().search("run a circuit on the Aer simulator with a seed", limit=3)
    assert hits
    assert "seed_simulator" in hits[0].content or "AerSimulator" in hits[0].content


def test_ranking_discounts_ubiquitous_terms():
    """'circuit' appears in most passages; it must not decide the ranking alone."""
    hits = _corpus().search("noise model", limit=3)
    assert "noise" in hits[0].content.lower()


def test_an_unrelated_query_scores_low_or_empty():
    hits = _corpus().search("sourdough starter hydration", limit=3)
    assert hits == [] or all(h.score < 3.0 for h in hits)


def test_search_is_stable_across_calls():
    corpus = _corpus()
    first = [p.ordinal for p in corpus.search("QAOA angles", limit=3)]
    second = [p.ordinal for p in corpus.search("QAOA angles", limit=3)]
    assert first == second


# --------------------------------------------------------------------------- #
# The refusal: the property that matters most
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "question",
    [
        "What is the best pizza in Tehran?",
        "How do I write a Python web server?",
        "Who won the world cup in 1998?",
    ],
)
def test_an_off_topic_question_is_refused(question):
    result = answer_extractively(question, _corpus().search(question, limit=6))
    assert result.kind == AnswerKind.NOT_COVERED
    assert result.claims == ()
    assert result.citations() == []
    assert "does not know" in result.note or "not" in result.note.lower()


@pytest.mark.parametrize(
    "question",
    [
        "How do I run a circuit on the Aer simulator with a seed?",
        "Can a simulator result beat an exact baseline?",
        "What does QAOA do for MaxCut?",
        "Why must a result have provenance?",
    ],
)
def test_an_on_topic_question_is_answered(question):
    result = answer_extractively(question, _corpus().search(question, limit=6))
    assert result.kind == AnswerKind.GROUNDED
    assert result.claims


def test_every_claim_carries_a_citation():
    """The core invariant: no unattributed statement can be returned."""
    result = answer_extractively(
        "How do I run a circuit on the Aer simulator?", _corpus().search("Aer simulator", limit=6)
    )
    assert result.claims
    for claim in result.claims:
        assert claim.sources, f"uncited claim: {claim.text!r}"
        for source in claim.sources:
            assert source["source"] and source["version"] is not None


def test_coverage_separates_topic_from_noise():
    corpus = _corpus()
    hits = corpus.search("Aer simulator seed", limit=4)
    best = hits[0]
    assert coverage("Aer simulator seed", best) > 0.5
    assert coverage("best pizza in Tehran", best) < 0.2


def test_support_requires_relative_not_absolute_score():
    """A weak hit must not be promoted just because it is the best of a bad set."""
    corpus = _corpus()
    hits = corpus.search("sourdough hydration", limit=4)
    assert support("sourdough hydration", hits) == []


# --------------------------------------------------------------------------- #
# The model path, exercised with a stub client
# --------------------------------------------------------------------------- #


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
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return _StubCompletion(self._content)


class _StubClient:
    def __init__(self, content, model="stub-model"):
        self.chat = type("Chat", (), {"completions": _StubCompletions(content)})()
        self._aether_model = model


def test_the_model_answer_keeps_only_cited_sentences():
    passages = _corpus().search("Aer simulator seed", limit=4)
    client = _StubClient("Use seed_simulator for reproducibility [1]. Quantum computers are magic.")

    result = answer_with_model("How do I seed the simulator?", passages, client)

    assert result.generated_by == "model"
    assert len(result.claims) == 1
    assert "seed_simulator" in result.claims[0].text
    assert "magic" not in result.claims[0].text
    assert result.claims[0].sources[0]["source"] == passages[0].source
    assert "removed" in result.note


@pytest.mark.parametrize("bad_ref", ["[x]", "[0]", "[99]", "[1,2]"])
def test_model_discards_malformed_and_out_of_range_references(bad_ref):
    passages = _corpus().search("Aer simulator seed", limit=4)
    result = answer_with_model(
        "How do I seed the simulator?", passages,
        _StubClient(f"Use seed_simulator for reproducibility {bad_ref}."),
    )
    assert result.kind == AnswerKind.NOT_COVERED
    assert not result.claims


def test_model_discards_fabricated_claim_with_in_range_citation():
    passages = _corpus().search("Aer simulator seed", limit=4)
    result = answer_with_model(
        "How do I seed the simulator?", passages,
        _StubClient("The moon is made of cheese and tastes delicious [1]."),
    )
    assert result.kind == AnswerKind.NOT_COVERED
    assert not result.claims


def test_model_preserves_correct_attribution_and_drops_uncited_sentence():
    passages = _corpus().search("Aer simulator seed", limit=4)
    result = answer_with_model(
        "How do I seed the simulator?", passages,
        _StubClient("Use seed_simulator for reproducibility [1]. This sentence has no reference."),
    )
    assert len(result.claims) == 1
    assert result.claims[0].sources == (passages[0].citation(),)
    assert "removed" in result.note


def test_a_model_answer_with_no_citations_is_discarded():
    passages = _corpus().search("Aer simulator seed", limit=4)
    client = _StubClient("Quantum computers will solve everything soon.")

    result = answer_with_model("How do I seed the simulator?", passages, client)

    assert result.kind == AnswerKind.NOT_COVERED
    assert result.claims == ()


def test_a_provider_failure_falls_back_to_quotes_not_to_silence():
    class _Broken:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("provider down")

        _aether_model = "x"

    passages = _corpus().search("Aer simulator seed", limit=4)
    result = answer("How do I seed the simulator?", passages, client=_Broken())

    assert result.generated_by == "extractive"
    assert result.kind == AnswerKind.GROUNDED
    assert "unavailable" in result.note


def test_the_prompt_numbers_the_passages_it_cites():
    passages = _corpus().search("Aer simulator seed", limit=2)
    prompt = build_prompt("How do I seed?", passages)
    assert "[1]" in prompt and "[2]" in prompt
    assert passages[0].source in prompt
    assert "How do I seed?" in prompt


def test_no_model_configured_uses_the_extractive_path():
    passages = _corpus().search("Aer simulator seed", limit=4)
    result = answer("How do I seed the simulator?", passages, client=None)
    assert result.generated_by == "extractive"


# --------------------------------------------------------------------------- #
# Corpus mechanics
# --------------------------------------------------------------------------- #


def test_an_empty_corpus_refuses_rather_than_crashing():
    result = answer_extractively("anything at all", [])
    assert result.kind == AnswerKind.NOT_COVERED


def test_the_seeded_corpus_is_versioned():
    corpus = _corpus()
    assert corpus.passages
    assert all(p.version for p in corpus.passages)
