from __future__ import annotations

from contextlib import nullcontext
import importlib.util
from pathlib import Path
import sys

import pytest

from app.services import embeddings, retrieval
from app.services.retrieval import Corpus, Passage

_BACKFILL_PATH = Path(__file__).resolve().parents[1] / "scripts" / "backfill_document_embeddings.py"
_BACKFILL_SPEC = importlib.util.spec_from_file_location("backfill_document_embeddings", _BACKFILL_PATH)
backfill = importlib.util.module_from_spec(_BACKFILL_SPEC)
_BACKFILL_SPEC.loader.exec_module(backfill)


def passage(ordinal: int, *, source: str = "guide", kind: str = "documentation") -> Passage:
    return Passage(source, "v1", ordinal, f"passage {ordinal} about qaoa", 1.0, kind)


def test_vector_path_is_disabled_and_encoder_import_is_lazy(monkeypatch):
    from app.core.config import Settings

    monkeypatch.delenv("USE_VECTOR_RETRIEVAL", raising=False)
    assert Settings(_env_file=None).use_vector_retrieval is False
    assert "sentence_transformers" not in sys.modules


def test_validate_embedding_requires_384_finite_values():
    valid = embeddings.validate_embedding([0.25] * embeddings.DIMENSIONS)
    assert len(valid) == 384
    assert valid[0] == 0.25

    with pytest.raises(ValueError, match="expected 384"):
        embeddings.validate_embedding([0.1])
    with pytest.raises(ValueError, match="non-finite"):
        embeddings.validate_embedding([float("nan")] * embeddings.DIMENSIONS)


def test_embed_texts_uses_offline_cached_model_by_default(monkeypatch):
    calls = []
    load_calls = []

    class FakeModel:
        def encode(self, texts, **kwargs):
            calls.append((texts, kwargs))
            return [[1.0 / 384**0.5] * 384 for _ in texts]

    def fake_load(*args, **kwargs):
        load_calls.append((args, kwargs))
        return FakeModel()

    monkeypatch.setattr(embeddings, "_load_model", fake_load)
    vectors = embeddings.embed_texts(["one", "two"])

    assert len(vectors) == 2
    assert all(len(vector) == 384 for vector in vectors)
    assert load_calls[0][1]["local_files_only"] is True
    assert calls[0][1]["normalize_embeddings"] is True
    with pytest.raises(ValueError, match="non-empty strings"):
        embeddings.embed_texts([" "])


def test_rrf_keeps_original_citation_and_content():
    lexical = [passage(7), passage(2)]
    semantic = [passage(2), passage(9)]

    fused = retrieval.reciprocal_rank_fusion(lexical, semantic, limit=3)

    assert fused[0].ordinal == 2
    assert fused[0].content == "passage 2 about qaoa"
    assert fused[0].citation() == {
        "source": "guide",
        "version": "v1",
        "ordinal": 2,
        "kind": "documentation",
    }
    assert len(fused) == 3


def test_retrieve_keeps_bm25_when_vector_flag_is_off(monkeypatch):
    lexical = [passage(3)]
    monkeypatch.setattr(retrieval.settings, "use_vector_retrieval", False)
    monkeypatch.setattr(retrieval, "load_corpus", lambda *_: Corpus(passages=[]).build())
    monkeypatch.setattr(Corpus, "search", lambda *_args, **_kwargs: lexical)
    monkeypatch.setattr(
        retrieval,
        "vector_search",
        lambda *_args, **_kwargs: pytest.fail("vector path must remain inactive"),
    )

    assert retrieval.retrieve(object(), "tenant-a", "qaoa", limit=1) == lexical


def test_retrieve_logs_and_falls_back_when_vector_search_fails(monkeypatch, caplog):
    lexical = [passage(4)]
    monkeypatch.setattr(retrieval.settings, "use_vector_retrieval", True)
    monkeypatch.setattr(retrieval, "load_corpus", lambda *_: Corpus(passages=[]).build())
    monkeypatch.setattr(Corpus, "search", lambda *_args, **_kwargs: lexical)

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("pgvector missing")

    monkeypatch.setattr(retrieval, "vector_search", unavailable)
    assert retrieval.retrieve(object(), "tenant-a", "qaoa", limit=1) == lexical
    assert "optional vector retrieval unavailable" in caplog.text


def test_vector_search_binds_tenant_and_freshness_predicates(monkeypatch):
    class Result:
        def mappings(self):
            return self

        def all(self):
            return [
                {
                    "source": "public-guide",
                    "version": "v2",
                    "ordinal": 5,
                    "content": "fresh public passage",
                    "score": 0.9,
                }
            ]

    class Session:
        statement = None
        params = None

        def begin_nested(self):
            return nullcontext()

        def execute(self, statement, params):
            self.statement = str(statement)
            self.params = params
            return Result()

    session = Session()
    monkeypatch.setattr(
        retrieval,
        "embed_texts",
        lambda _texts: [tuple([0.01] * 384)],
    )

    result = retrieval.vector_search(session, "tenant-123", "qaoa", limit=8)

    assert "tenant_id IS NULL OR tenant_id = :tenant_id" in session.statement
    assert "embedding_model = :model" in session.statement
    assert "embedding_revision = :revision" in session.statement
    assert "embedding_content_md5 = md5(content)" in session.statement
    assert session.params["tenant_id"] == "tenant-123"
    assert session.params["limit"] == 8
    assert result[0].citation()["ordinal"] == 5
    assert result[0].content == "fresh public passage"


def test_backfill_rejects_application_role_and_requires_update_permission():
    class ScalarResult:
        def __init__(self, value):
            self.value = value

        def scalar_one(self):
            return self.value

    class FakeConnection:
        def __init__(self, values):
            self.values = iter(values)

        def execute(self, _statement):
            return ScalarResult(next(self.values))

    with pytest.raises(RuntimeError, match="must not connect as the application role"):
        backfill._require_maintenance_connection(FakeConnection(["aether_app"]))
    with pytest.raises(RuntimeError, match="lacks UPDATE privilege"):
        backfill._require_maintenance_connection(FakeConnection(["maintenance", False]))
    assert backfill._require_maintenance_connection(FakeConnection(["aether", True])) == "aether"
