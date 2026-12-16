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
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQJob, JobStatus as RQJobStatus

from app.core.config import settings
from app.core.database import SessionLocal, bind_tenant
from app.models import Job, JobStatus, JobType
from app.services.runner import run_quantum_job

logger = logging.getLogger("aether.worker")

QUEUE_NAME = "aether-quantum"


def execute_quantum_job(job_id: str, tenant_id: str) -> dict:
    """RQ entry point.

    The tenant travels with the job as an argument rather than being looked up:
    a worker session starts with no context bound, and with no context RLS hides
    every tenant's rows -- including the rows needed to discover the tenant. The
    caller that queued the job knows it, so it is passed and bound before the row
    is read. It is an id, not a credential: the row is still filtered by RLS once
    bound, so a wrong tenant finds nothing and fails loudly.
    """
    session = SessionLocal()
    try:
        bind_tenant(session, tenant_id)
        job = session.get(Job, uuid.UUID(job_id))
        if job is None:
            raise RuntimeError(f"job {job_id} does not exist for tenant {tenant_id}")
        return run_quantum_job(session, job.id)
    finally:
        session.close()


def enqueue(redis: Redis, job_id: uuid.UUID, tenant_id: uuid.UUID | str) -> str:
    """Persist a stable RQ id, then push the approved job onto the queue.

    The tenant is required, not derived: see ``execute_quantum_job``. The stable
    RQ id is committed before Redis is contacted, so a lost Redis acknowledgement
    can be retried with the same identity. A retry reuses an active RQ job; it
    refuses to silently re-run a terminal RQ job while the Aether row still says
    QUEUED, because that state needs reconciliation rather than duplication.
    """
    session = SessionLocal()
    try:
        bind_tenant(session, tenant_id)
        job = session.get(Job, job_id)
        if job is None or job.tenant_id != uuid.UUID(str(tenant_id)):
            raise RuntimeError(f"job {job_id} does not exist for tenant {tenant_id}")
        if job.type != JobType.QUANTUM:
            raise RuntimeError(f"job {job_id} is not a quantum job")
        if job.status != JobStatus.QUEUED:
            raise RuntimeError(f"job {job_id} is {job.status}, not queued for dispatch")
        # Persist the dispatch identity before touching Redis. If delivery succeeds
        # but its acknowledgement is lost, a retry can find the same RQ item.
        # Preserve IDs created by earlier versions when they were recorded.
        rq_job_id = job.rq_job_id or f"aether-quantum-{job_id.hex}"
        if job.rq_job_id is None:
            job.rq_job_id = rq_job_id
        session.commit()
    finally:
        session.close()

    queue = Queue(QUEUE_NAME, connection=redis)
    lock = redis.lock(
        f"aether:dispatch:{rq_job_id}", timeout=60, blocking_timeout=30
    )
    with lock:
        try:
            rq_job = RQJob.fetch(rq_job_id, connection=redis)
        except NoSuchJobError:
            rq_job = queue.enqueue(
                execute_quantum_job,
                str(job_id),
                str(tenant_id),
                job_timeout=600,
                job_id=rq_job_id,
            )
        else:
            if rq_job.args != (str(job_id), str(tenant_id)):
                raise RuntimeError(f"RQ job id collision for Aether job {job_id}")
            if rq_job.get_status(refresh=True) not in (
                RQJobStatus.QUEUED,
                RQJobStatus.STARTED,
            ):
                raise RuntimeError(
                    f"RQ job {rq_job_id} is terminal while Aether job {job_id} "
                    "remains queued; manual reconciliation is required"
                )

    return rq_job_id


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    redis = Redis.from_url(settings.redis_url)
    queue = Queue(QUEUE_NAME, connection=redis)
    logger.info("worker listening on %s (queue=%s)", settings.redis_url, QUEUE_NAME)
    Worker([queue], connection=redis).work()


if __name__ == "__main__":
    main()
