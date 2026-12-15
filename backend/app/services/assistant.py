"""The assistant: grounded answers, or an honest refusal.

This module holds the part of the assistant that must be trustworthy, and it is
deliberately separate from any model provider:

* **It answers only from retrieved passages.** With no passage above the support
  threshold, the answer is "the documentation does not cover this" — not a
  plausible paragraph. That refusal is a feature, and it is tested.
* **Every claim is attributed.** An answer is a list of claims, each naming the
  passages it came from. An unattributed claim is not representable, so the
  "hallucinates APIs" risk from the project's own risk table has no room to
  appear in the data model.
* **The model is optional.** With no API key configured, a deterministic
  extractive answerer is used: it quotes the best passages rather than inventing
  prose. That keeps the product usable and the tests offline.

The extractive path is not a placeholder for the model — it is the fallback that
runs when the model is unavailable, and it is held to the same citation rule.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from app.services.retrieval import Passage, tokenize

# Absolute score thresholds are meaningless for BM25: the scale depends on the
# corpus size, the document length and the inverse document frequency, so a
# constant tuned on one corpus rejects everything on another. The threshold is
# therefore relative — a passage must score at least this fraction of the best
# match — and a query must share this share of its content words with the best
# passage before anything is answered at all.
# Measured on the seeded corpus: an on-topic question matches ~0.7 of its terms
# in the top passage, an off-topic one (asking about pizza) matches ~0.25.
SUPPORT_RATIO = 0.35
MIN_COVERAGE = 0.45

# Beyond this the context stops being a citation and becomes a dump.
MAX_PASSAGES = 4


class AnswerKind:
    GROUNDED = "grounded"
    NOT_COVERED = "not_covered"


@dataclass(frozen=True)
class Claim:
    """One statement and the passages that support it."""

    text: str
    sources: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "sources": list(self.sources)}


@dataclass(frozen=True)
class Answer:
    kind: str
    claims: tuple[Claim, ...]
    passages: tuple[Passage, ...] = ()
    generated_by: str = "extractive"
    note: str = ""

    @property
    def is_grounded(self) -> bool:
        return self.kind == AnswerKind.GROUNDED

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "claims": [c.as_dict() for c in self.claims],
            "passages": [p.as_dict() for p in self.passages],
            "generated_by": self.generated_by,
            "note": self.note,
        }

    def citations(self) -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []
        for claim in self.claims:
            for source in claim.sources:
                if source not in seen:
                    seen.append(source)
        return seen


def coverage(question: str, passage: Passage) -> float:
    """The share of the question's content words that the passage contains.

    This is what tells "the simulator's seed" apart from "the best pizza": both
    share a word or two with some passage, but only one shares most of them.
    """
    terms = set(tokenize(question))
    if not terms:
        return 0.0
    return len(terms & set(tokenize(passage.content))) / len(terms)


def support(question: str, passages: Sequence[Passage]) -> list[Passage]:
    """The passages that may be used as evidence for this question."""
    if not passages:
        return []
    best = max(p.score for p in passages)
    if best <= 0:
        return []
    qualifying = [
        p
        for p in passages
        if p.score >= SUPPORT_RATIO * best and coverage(question, p) >= MIN_COVERAGE
    ]
    return qualifying[:MAX_PASSAGES]


def _sentences(text: str) -> list[str]:
    out: list[str] = []
    for chunk in text.replace("\n", " ").split(". "):
        cleaned = chunk.strip().strip(".")
        if len(cleaned.split()) >= 4:
            out.append(cleaned + ".")
    return out


def _best_sentences(passage: Passage, question: str, *, limit: int = 2) -> list[str]:
    """The sentences of a passage that actually answer the question.

    Quoting the whole passage would pad the answer with irrelevant prose; picking
    by term overlap keeps the quote tied to what was asked.
    """
    terms = set(tokenize(question))
    scored = []
    for sentence in _sentences(passage.content):
        overlap = len(terms & set(tokenize(sentence)))
        if overlap:
            scored.append((overlap, sentence))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [s for _, s in scored[:limit]]


def answer_extractively(question: str, passages: Sequence[Passage]) -> Answer:
    """Answer by quoting, with a citation on every quote.

    This is the path used when no model is configured, and the same rule applies:
    a sentence is only used if it came from a retrieved passage.
    """
    supported = support(question, passages)
    if not supported:
        return Answer(
            kind=AnswerKind.NOT_COVERED,
            claims=(),
            passages=tuple(passages[:MAX_PASSAGES]),
            generated_by="extractive",
            note=(
                "No indexed passage supports an answer to this question. Rather than "
                "guess, the assistant reports that it does not know."
            ),
        )

    claims: list[Claim] = []
    for passage in supported:
        for sentence in _best_sentences(passage, question):
            claims.append(Claim(text=sentence, sources=(passage.citation(),)))
        if len(claims) >= 4:
            break

    if not claims:  # pragma: no cover - a scored passage always shares a term
        return Answer(
            kind=AnswerKind.NOT_COVERED,
            claims=(),
            passages=tuple(supported),
            generated_by="extractive",
            note="Passages matched, but no sentence in them answers the question.",
        )

    return Answer(
        kind=AnswerKind.GROUNDED,
        claims=tuple(claims),
        passages=tuple(supported),
        generated_by="extractive",
        note="Quoted directly from the cited passages; nothing was paraphrased.",
    )


# --------------------------------------------------------------------------- #
# Model-backed answering
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = """You are Aether's quantum research assistant.

Rules you must follow, in order of importance:
1. Answer ONLY from the numbered passages given to you. If they do not answer the
   question, say so plainly and stop. Never fill the gap from memory.
2. Cite the passage number for every factual statement, like [1] or [2].
3. Never claim a quantum advantage. If a measured result is mentioned, state its
   provenance (measured, estimated or prior) and its interval if one is given.
4. Code you produce is untested unless it was executed. Say which it is.
5. If the question asks something the passages contradict, say they disagree and
   show both.

Answer in at most 150 words."""


def build_prompt(question: str, passages: Sequence[Passage]) -> str:
    blocks = []
    for i, passage in enumerate(passages, start=1):
        header = f"[{i}] {passage.source} (version {passage.version}, chunk {passage.ordinal})"
        blocks.append(f"{header}\n{passage.content}")
    return "Passages:\n\n" + "\n\n".join(blocks) + f"\n\nQuestion: {question}"


def answer_with_model(question: str, passages: Sequence[Passage], client: Any) -> Answer:
    """Ask a chat model, then attach the passages it was given as the sources.

    The model's text is split into sentences and each is attributed to the
    passage numbers it cites. A sentence citing nothing is dropped: an
    unattributed sentence is exactly the hallucination this design exists to
    prevent.
    """
    supported = support(question, passages)
    if not supported:
        return answer_extractively(question, passages)

    completion = client.chat.completions.create(
        model=getattr(client, "_aether_model", "gpt-4o-mini"),
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(question, supported)},
        ],
        temperature=0,
    )
    text = (completion.choices[0].message.content or "").strip()

    import re

    claims: list[Claim] = []
    dropped = 0
    for sentence in _sentences(text):
        references = re.findall(r"\[([^\]]*)\]", sentence)
        cited = [int(ref) for ref in references if ref.isdecimal()]
        # A sentence is eligible only when every bracketed reference is well
        # formed, in range, and its cited passage has lexical support for it.
        malformed = any(not ref.isdecimal() for ref in references)
        if not references or malformed or any(n < 1 or n > len(supported) for n in cited):
            dropped += 1
            continue
        claim_terms = set(tokenize(re.sub(r"\[\d+\]", "", sentence)))
        cited_passages = [supported[n - 1] for n in sorted(set(cited))]
        if not any(claim_terms & set(tokenize(p.content)) for p in cited_passages):
            dropped += 1
            continue
        sources = tuple(p.citation() for p in cited_passages)
        claims.append(Claim(text=sentence, sources=sources))

    note = "Generated from the cited passages."
    if dropped:
        note += f" {dropped} sentence(s) without a citation were removed."

    if not claims:
        return Answer(
            kind=AnswerKind.NOT_COVERED,
            claims=(),
            passages=tuple(supported),
            generated_by="model",
            note="The model produced no citable statement; nothing was returned as an answer.",
        )

    return Answer(
        kind=AnswerKind.GROUNDED,
        claims=tuple(claims),
        passages=tuple(supported),
        generated_by="model",
        note=note,
    )


def answer(question: str, passages: Sequence[Passage], client: Any = None) -> Answer:
    if client is None:
        return answer_extractively(question, passages)
    try:
        return answer_with_model(question, passages, client)
    except Exception:
        # A provider outage must not become a fabricated answer.
        fallback = answer_extractively(question, passages)
        return Answer(
            kind=fallback.kind,
            claims=fallback.claims,
            passages=fallback.passages,
            generated_by="extractive",
            note=fallback.note + " (the language model was unavailable, so quotes were used)",
        )


__all__ = [
    "Answer",
    "AnswerKind",
    "Claim",
    "MAX_PASSAGES",
    "MIN_COVERAGE",
    "SUPPORT_RATIO",
    "coverage",
    "support",
    "SYSTEM_PROMPT",
    "answer",
    "answer_extractively",
    "answer_with_model",
    "build_prompt",
]
