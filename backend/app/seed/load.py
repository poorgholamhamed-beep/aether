"""Index the shared documentation corpus into `documentation_chunks`.

Idempotent: re-running replaces the shared corpus rather than duplicating it.

    python -m app.seed.load
"""

from __future__ import annotations

import logging

from sqlalchemy import delete

from app.core.database import SessionLocal
from app.models import DocumentationChunk
from app.seed.docs_qiskit import PASSAGES, QISKIT_VERSION

logger = logging.getLogger("aether.seed")

SOURCE = "qiskit-documentation"


def load(session) -> int:
    session.execute(
        delete(DocumentationChunk).where(
            DocumentationChunk.tenant_id.is_(None),
            DocumentationChunk.source == SOURCE,
        )
    )
    written = 0
    for ordinal, text in PASSAGES:
        session.add(
            DocumentationChunk(
                tenant_id=None,
                source=SOURCE,
                version=QISKIT_VERSION,
                ordinal=ordinal,
                content=text,
            )
        )
        written += 1
    session.commit()
    return written


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    session = SessionLocal()
    try:
        n = load(session)
        logger.info("indexed %s documentation chunks", n)
    finally:
        session.close()


if __name__ == "__main__":
    main()
