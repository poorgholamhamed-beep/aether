"""The RQ worker: consumes approved quantum jobs from the queue.

Run it beside the API:

    python -m app.worker

It shares the runner with the API's inline mode, so there is exactly one
implementation of "run an approved job and record what happened".
"""

from __future__ import annotations

import logging
import uuid

from redis import Redis
from rq import Queue, Worker

from app.core.config import settings
from app.core.database import SessionLocal, bind_tenant
from app.models import Job, JobType
from app.services.runner import run_quantum_job

logger = logging.getLogger("aether.worker")

QUEUE_NAME = "aether-quantum"


def execute_quantum_job(job_id: str) -> dict:
    """RQ entry point. Takes the id, not the object, so a retry re-reads state."""
    session = SessionLocal()
    try:
        job = session.get(Job, uuid.UUID(job_id))
        if job is None:
            raise RuntimeError(f"job {job_id} does not exist")
        bind_tenant(session, job.tenant_id)
        return run_quantum_job(session, job.id)
    finally:
        session.close()


def enqueue(redis: Redis, job_id: uuid.UUID) -> str:
    """Push an approved job onto the queue and record the RQ id on the job row."""
    queue = Queue(QUEUE_NAME, connection=redis)
    rq_job = queue.enqueue(execute_quantum_job, str(job_id), job_timeout=600)
    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        if job is not None and job.type == JobType.QUANTUM:
            # Only the RQ id is recorded: the job row stays QUEUED until the worker
            # actually picks it up, so the database never claims a run has started.
            job.rq_job_id = rq_job.id
            session.commit()
    finally:
        session.close()
    return rq_job.id


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    redis = Redis.from_url(settings.redis_url)
    queue = Queue(QUEUE_NAME, connection=redis)
    logger.info("worker listening on %s (queue=%s)", settings.redis_url, QUEUE_NAME)
    Worker([queue], connection=redis).work()


if __name__ == "__main__":
    main()
