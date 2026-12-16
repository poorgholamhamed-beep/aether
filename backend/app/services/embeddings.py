"""Pinned, local-only sentence embeddings used by the optional RAG vector path.

The module intentionally imports sentence-transformers only when embeddings are
requested. Application startup, the assistant-provider gate, and the advisor do
not load this model. Runtime inference is cache-only; the explicit backfill or
evaluation command may opt into downloading the pinned artifact.
"""
from __future__ import annotations

from functools import lru_cache
import math
from typing import Sequence

from app.core.config import settings

MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
DIMENSIONS = 384


class EmbeddingUnavailable(RuntimeError):
    """The optional local encoder is absent or cannot be loaded."""


def validate_embedding(values: Sequence[float]) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    if len(vector) != DIMENSIONS:
        raise ValueError(f"expected {DIMENSIONS} embedding dimensions; received {len(vector)}")
    if not all(math.isfinite(value) for value in vector):
        raise ValueError("embedding contains a non-finite value")
    return vector


@lru_cache(maxsize=2)
def _load_model(model_id: str, revision: str, *, local_files_only: bool):
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise EmbeddingUnavailable(
            "vector retrieval requires backend/requirements-vector.lock"
        ) from exc
    try:
        return SentenceTransformer(
            model_id,
            revision=revision,
            device="cpu",
            local_files_only=local_files_only,
            trust_remote_code=False,
        )
    except Exception as exc:
        mode = "locally cached" if local_files_only else "downloadable"
        raise EmbeddingUnavailable(
            f"pinned embedding model is not {mode} or could not be loaded"
        ) from exc


def embed_texts(
    texts: Sequence[str],
    *,
    allow_download: bool = False,
    batch_size: int = 32,
    model_id: str | None = None,
    revision: str | None = None,
) -> list[tuple[float, ...]]:
    """Encode texts locally, normalize vectors, and validate the fixed schema."""
    if not texts:
        return []
    if any(not isinstance(text, str) or not text.strip() for text in texts):
        raise ValueError("embedding inputs must be non-empty strings")
    model = _load_model(
        model_id or settings.embedding_model,
        revision or settings.embedding_revision,
        local_files_only=not allow_download,
    )
    try:
        encoded = model.encode(
            list(texts),
            batch_size=batch_size,
            show_progress_bar=False,
            convert_to_numpy=True,
            normalize_embeddings=True,
            precision="float32",
        )
    except Exception as exc:
        raise EmbeddingUnavailable("local embedding inference failed") from exc
    return [validate_embedding(row) for row in encoded]


__all__ = [
    "DIMENSIONS",
    "MODEL_ID",
    "MODEL_REVISION",
    "EmbeddingUnavailable",
    "embed_texts",
    "validate_embedding",
]
