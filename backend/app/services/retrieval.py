"""Retrieval over the documentation corpus and the tenant's own evidence.

The assistant must never answer from the model's memory alone. This module is
what it answers *from*, and it has three properties that matter:

1. **Lexical, not vector, by default.** The local PostgreSQL has no pgvector, and
   a lexical ranker (BM25) needs no model download, no API key, and no embedding
   drift. It also gives an exact score, which makes retrieval testable.
2. **Tenant-scoped.** The shared corpus (``tenant_id IS NULL``) is readable by
   everyone; a tenant's own evidence is readable only by that tenant. That rule
   is applied here and again by row-level security.
3. **Every hit is citable.** A passage carries its source, version and ordinal, so
   an answer can name where each claim came from instead of asserting it.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import DocumentationChunk, EvidenceRecord

_TOKEN = re.compile(r"[a-z0-9_]+")

# Words that carry no retrieval signal in this corpus. A tiny list on purpose:
# an aggressive stop-list removes the words that make a question specific.
_STOP = frozenset(
    """a an and are as at be by can do does for from has have how i if in into is it
    its of on or that the their then there these this to was what when where which
    who why will with you your""".split()
)


def tokenize(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1]


@dataclass(frozen=True)
class Passage:
    """One citable unit of context."""

    source: str
    version: str
    ordinal: int
    content: str
    score: float
    kind: str = "documentation"  # documentation | evidence

    def citation(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "version": self.version,
            "ordinal": self.ordinal,
            "kind": self.kind,
        }

    def as_dict(self) -> dict[str, Any]:
        return {**self.citation(), "content": self.content, "score": round(self.score, 4)}


@dataclass
class Corpus:
    """An in-memory BM25 index over whatever rows were loaded."""

    passages: list[Passage] = field(default_factory=list)
    _tf: list[Counter] = field(default_factory=list)
    _lengths: list[int] = field(default_factory=list)
    _df: Counter = field(default_factory=Counter)
    _avg_length: float = 0.0

    def build(self) -> "Corpus":
        self._tf = [Counter(tokenize(p.content)) for p in self.passages]
        self._lengths = [sum(c.values()) for c in self._tf]
        self._df = Counter()
        for counts in self._tf:
            for term in counts:
                self._df[term] += 1
        self._avg_length = (sum(self._lengths) / len(self._lengths)) if self._lengths else 0.0
        return self

    def search(self, query: str, *, limit: int = 5, k1: float = 1.5, b: float = 0.75) -> list[Passage]:
        """BM25 over the loaded passages.

        BM25 rather than raw term overlap because it discounts a term that appears
        in most passages and normalises for length — the two failure modes of a
        naive count on a corpus of documentation pages.
        """
        terms = tokenize(query)
        if not terms or not self.passages:
            return []

        n = len(self.passages)
        scored: list[tuple[float, Passage]] = []
        for i, passage in enumerate(self.passages):
            counts = self._tf[i]
            length = self._lengths[i] or 1
            score = 0.0
            for term in terms:
                tf = counts.get(term, 0)
                if not tf:
                    continue
                df = self._df.get(term, 0) or 1
                idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
                denom = tf + k1 * (1.0 - b + b * length / (self._avg_length or 1.0))
                score += idf * (tf * (k1 + 1.0)) / denom
            if score > 0:
                scored.append((score, passage))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [
            Passage(
                source=p.source,
                version=p.version,
                ordinal=p.ordinal,
                content=p.content,
                score=s,
                kind=p.kind,
            )
            for s, p in scored[:limit]
        ]


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def _evidence_passages(record: EvidenceRecord) -> Iterable[Passage]:
    """Render a finalized evidence record as retrievable text.

    A record is a dict of sections; flattened naively it would be unreadable, so
    the parts a researcher actually asks about are named explicitly.
    """
    manifest = record.manifest or {}
    sections = manifest.get("sections") or {}
    baseline = sections.get("baseline") or {}
    run = sections.get("quantum_run") or {}
    comparison = sections.get("comparison") or {}

    lines = [
        f"Experiment evidence record, sequence {record.sequence}, status {record.status}.",
        f"Policy version {record.policy_version}.",
        f"Baseline method {baseline.get('method', 'unknown')} scored {baseline.get('cut_value', '?')}"
        f" (exact: {baseline.get('exact')}).",
        f"Quantum candidate on {run.get('backend', 'unknown')} scored {run.get('cut_value', '?')}"
        f" with {run.get('shots', '?')} shots and seed {run.get('seed', '?')}.",
        f"Comparison verdict: {comparison.get('verdict', 'unknown')}.",
    ]
    quality = comparison.get("quality") or {}
    if quality:
        lines.append(
            f"Quality ratio to baseline {quality.get('value')} with provenance "
            f"{quality.get('provenance')} and interval {quality.get('ci95')}."
        )
    return [
        Passage(
            source=f"evidence:{record.experiment_id}",
            version=record.evidence_version,
            ordinal=record.sequence,
            content="\n".join(lines),
            score=0.0,
            kind="evidence",
        )
    ]


def load_corpus(session: Session, tenant_id) -> Corpus:
    """Load the shared documentation plus this tenant's finalized evidence."""
    doc_rows = session.execute(
        select(DocumentationChunk).where(
            or_(DocumentationChunk.tenant_id.is_(None), DocumentationChunk.tenant_id == tenant_id)
        )
    ).scalars().all()

    evidence_rows = session.execute(
        select(EvidenceRecord).where(
            EvidenceRecord.tenant_id == tenant_id,
            EvidenceRecord.status == "FINALIZED",
        )
    ).scalars().all()

    passages = [
        Passage(
            source=row.source,
            version=row.version,
            ordinal=row.ordinal,
            content=row.content,
            score=0.0,
        )
        for row in doc_rows
    ]
    for record in evidence_rows:
        passages.extend(_evidence_passages(record))

    return Corpus(passages=passages).build()


def retrieve(session: Session, tenant_id, query: str, *, limit: int = 5) -> list[Passage]:
    return load_corpus(session, tenant_id).search(query, limit=limit)


__all__ = ["Corpus", "Passage", "load_corpus", "retrieve", "tokenize"]
