#!/usr/bin/env python3
"""Offline BM25/vector retrieval comparison; does not touch Aether's runtime.

Run from ``backend/`` after installing ``requirements-vector.lock``:

    python scripts/evaluate_retrieval.py --allow-download \
      --output ../artifacts/retrieval-evaluation.json

Only the repository's public seeded Qiskit documentation and the fixed, reviewed
query/label set are embedded. No tenant evidence, API request, or advisor candidate
is read or changed. The 0.05 MRR@3 uplift gate and RRF constant are predeclared.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.seed.docs_qiskit import PASSAGES, QISKIT_VERSION
from app.seed.retrieval_benchmark import QUERIES
from app.services.embeddings import embed_texts
from app.services.retrieval import Corpus, Passage, reciprocal_rank_fusion

RRF_K = 60
MIN_MRR_UPLIFT = 0.05
K = 3


def _metrics(ranked, relevant: int) -> dict[str, float]:
    ordinals = [item.ordinal for item in ranked[:K]]
    try:
        rank = ordinals.index(relevant) + 1
    except ValueError:
        rank = 0
    return {
        "recall_at_3": float(rank > 0),
        "mrr_at_3": 1.0 / rank if rank else 0.0,
        "ndcg_at_3": 1.0 / __import__("math").log2(rank + 1) if rank else 0.0,
    }


def _average(rows: list[dict[str, float]]) -> dict[str, float]:
    return {key: round(sum(row[key] for row in rows) / len(rows), 6) for key in rows[0]}


def evaluate(*, allow_download: bool) -> dict:
    passages = [
        Passage("qiskit-documentation", QISKIT_VERSION, ordinal, text, 0.0)
        for ordinal, text in PASSAGES
    ]
    corpus = Corpus(passages=passages).build()
    inputs = [p.content for p in passages] + [question for question, _ in QUERIES]
    embeddings = embed_texts(inputs, allow_download=allow_download)
    doc_vectors = embeddings[: len(passages)]
    query_vectors = embeddings[len(passages) :]

    baseline_rows = []
    vector_rows = []
    hybrid_rows = []
    details = []
    for (question, relevant), query_vector in zip(QUERIES, query_vectors):
        lexical = corpus.search(question, limit=len(passages))
        semantic_scores = [sum(a * b for a, b in zip(query_vector, doc)) for doc in doc_vectors]
        semantic = [
            Passage(
                source=passages[index].source,
                version=passages[index].version,
                ordinal=passages[index].ordinal,
                content=passages[index].content,
                score=score,
                kind=passages[index].kind,
            )
            for index, score in sorted(
                enumerate(semantic_scores), key=lambda pair: (-pair[1], passages[pair[0]].ordinal)
            )
        ]
        fused = reciprocal_rank_fusion(lexical, semantic, limit=len(passages), k=RRF_K)
        baseline_rows.append(_metrics(lexical, relevant))
        vector_rows.append(_metrics(semantic, relevant))
        hybrid_rows.append(_metrics(fused, relevant))
        details.append(
            {
                "query": question,
                "relevant_ordinal": relevant,
                "bm25_top3": [p.ordinal for p in lexical[:K]],
                "vector_top3": [p.ordinal for p in semantic[:K]],
                "hybrid_top3": [p.ordinal for p in fused[:K]],
            }
        )

    bm25 = _average(baseline_rows)
    vector = _average(vector_rows)
    hybrid = _average(hybrid_rows)
    report = {
        "format_version": 1,
        "corpus": "backend/app/seed/docs_qiskit.py",
        "corpus_passage_count": len(passages),
        "corpus_sha256": hashlib.sha256(
            json.dumps(PASSAGES, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
        "benchmark_query_count": len(QUERIES),
        "benchmark_sha256": hashlib.sha256(
            json.dumps(QUERIES, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
        "embedding_model": settings.embedding_model,
        "embedding_revision": settings.embedding_revision,
        "device": "cpu",
        "normalization": "l2",
        "fusion": {"method": "reciprocal_rank_fusion", "k": RRF_K},
        "cutoff": K,
        "predeclared_gate": {
            "minimum_hybrid_mrr_at_3_uplift_over_bm25": MIN_MRR_UPLIFT,
            "hybrid_recall_at_3_must_not_regress": True,
        },
        "metrics": {"bm25": bm25, "vector": vector, "hybrid": hybrid},
        "gate_passed": (
            hybrid["mrr_at_3"] >= bm25["mrr_at_3"] + MIN_MRR_UPLIFT
            and hybrid["recall_at_3"] >= bm25["recall_at_3"]
        ),
        "results": details,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="download the immutable public model revision if it is not cached",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("../artifacts/retrieval-evaluation.json"),
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    report = evaluate(allow_download=args.allow_download)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("metrics", "gate_passed")}, indent=2))
    print(f"report: {args.output}")
    return 0 if report["gate_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
