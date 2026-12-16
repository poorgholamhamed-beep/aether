#!/usr/bin/env python3
"""Backfill pgvector embeddings for shared documentation only.

This maintenance command is intentionally separate from web requests. It refuses
the normal ``aether_app`` connection and requires ``AETHER_VECTOR_ADMIN_DATABASE_URL``
so no new tenant RLS update policy is needed. It never reads tenant-owned chunks or
evidence. The model runs locally; downloading model files requires an explicit flag.

Run after migrations and after loading the shared seed corpus:

    AETHER_VECTOR_ADMIN_DATABASE_URL=... python scripts/backfill_document_embeddings.py --allow-download
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text

from app.core.config import settings
from app.services.embeddings import embed_texts

BATCH_SIZE = 32


def _require_maintenance_connection(conn) -> str:
    user = conn.execute(text("SELECT current_user")).scalar_one()
    if user == "aether_app":
        raise RuntimeError("vector backfill must not connect as the application role")
    can_update = conn.execute(
        text("SELECT has_table_privilege(current_user, 'documentation_chunks', 'UPDATE')")
    ).scalar_one()
    if not can_update:
        raise RuntimeError("maintenance role lacks UPDATE privilege on documentation_chunks")
    return user


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-download",
        action="store_true",
        help="download the immutable public model revision if it is not cached",
    )
    args = parser.parse_args()
    database_url = os.environ.get("AETHER_VECTOR_ADMIN_DATABASE_URL")
    if not database_url:
        parser.error("AETHER_VECTOR_ADMIN_DATABASE_URL must be set to a maintenance/owner URL")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    engine = create_engine(database_url, pool_pre_ping=True, future=True)
    processed = updated = skipped = 0
    try:
        with engine.begin() as conn:
            maintenance_user = _require_maintenance_connection(conn)
            logging.info(
                "backfill connected with maintenance role",
                extra={"database_role": maintenance_user},
            )
            column_type = conn.execute(
                text(
                    """SELECT format_type(a.atttypid, a.atttypmod)
                       FROM pg_attribute a
                       WHERE a.attrelid = 'documentation_chunks'::regclass
                         AND a.attname = 'embedding' AND NOT a.attisdropped"""
                )
            ).scalar_one_or_none()
            if column_type != "vector(384)":
                raise RuntimeError(
                    "documentation_chunks.embedding is not vector(384); install pgvector "
                    "and create the database using the vector-enabled migration path"
                )

            last_id = 0
            while True:
                rows = conn.execute(
                    text(
                        """SELECT id, content FROM documentation_chunks
                           WHERE tenant_id IS NULL AND id > :last_id
                           ORDER BY id LIMIT :batch_size"""
                    ),
                    {"last_id": last_id, "batch_size": BATCH_SIZE},
                ).mappings().all()
                if not rows:
                    break
                last_id = rows[-1]["id"]
                vectors = embed_texts(
                    [row["content"] for row in rows],
                    allow_download=args.allow_download,
                    batch_size=BATCH_SIZE,
                    model_id=settings.embedding_model,
                    revision=settings.embedding_revision,
                )
                for row, vector in zip(rows, vectors):
                    processed += 1
                    content = row["content"]
                    content_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    content_md5 = hashlib.md5(content.encode("utf-8"), usedforsecurity=False).hexdigest()
                    vector_literal = "[" + ",".join(format(value, ".9g") for value in vector) + "]"
                    result = conn.execute(
                        text(
                            """UPDATE documentation_chunks
                               SET embedding = CAST(:embedding AS vector(384)),
                                   embedding_model = :model,
                                   embedding_revision = :revision,
                                   embedding_content_sha256 = :content_sha256,
                                   embedding_content_md5 = :content_md5
                               WHERE id = :id AND tenant_id IS NULL AND content = :content
                                 AND (embedding IS NULL
                                   OR embedding_model IS DISTINCT FROM :model
                                   OR embedding_revision IS DISTINCT FROM :revision
                                   OR embedding_content_sha256 IS DISTINCT FROM :content_sha256
                                   OR embedding_content_md5 IS DISTINCT FROM :content_md5)"""
                        ),
                        {
                            "embedding": vector_literal,
                            "model": settings.embedding_model,
                            "revision": settings.embedding_revision,
                            "content_sha256": content_sha256,
                            "content_md5": content_md5,
                            "id": row["id"],
                            "content": content,
                        },
                    )
                    if result.rowcount:
                        updated += 1
                    else:
                        skipped += 1
        print(
            json.dumps(
                {
                    "result": "PASS",
                    "shared_rows_seen": processed,
                    "rows_updated": updated,
                    "rows_already_current_or_changed": skipped,
                    "model": settings.embedding_model,
                    "revision": settings.embedding_revision,
                    "tenant_rows_read": 0,
                },
                indent=2,
            )
        )
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
