# Running Aether in Docker

Verified on Windows 11 with Docker Desktop 29.10.1 (WSL 2 backend), against the
`docker-compose.yml` in the repository root.

```bash
docker build -t aether-sandbox:latest backend/sandbox   # artifact execution image
docker compose up -d --build
curl http://127.0.0.1:8000/api/v1/health
```

Six containers: `aether-postgres` (pgvector/pgvector:pg16, healthy),
`aether-redis`, `aether-migrate` (runs `alembic upgrade head` and exits 0),
`aether-sandbox-runner` (internal HTTP sidecar, no published port),
`aether-backend`, `aether-worker`.

## What the container stack proves

- The migration runs on a **real pgvector-enabled PostgreSQL**, so
  `documentation_chunks.embedding` is a `vector` column here rather than the
  `TEXT` fallback the local PostgreSQL forces.
- The API and worker connect as `aether_app`, which is not the table owner, so
  Row Level Security is actually in force (see `tests/test_validation.py`).
- A submission goes submit → exact baseline → decision → **queued quantum job** →
  worker picks it up → run → evidence finalized. Verified: `approved: quantum job
  queued` at submit, `FINALIZED` with both jobs `SUCCEEDED` afterwards, and the
  worker logging `Job OK`.
- Artifact execution works through the sandbox sidecar. The backend sets
  `SANDBOX_RUNNER_URL=http://sandbox-runner:9000`; only `sandbox-runner` mounts
  `/var/run/docker.sock` and applies the fixed isolation command, while the
  backend has the Docker CLI copied from `docker:29-cli` but no socket
  (`/var/run/docker.sock` is absent). Verified from the backend container:
  `execute_python('print(6 * 7)')` returned exit code 0, stdout `'42\n'`,
  `timed_out=False`.

## Two defects this stack found

Both were invisible on the local single-process setup and are now fixed.

1. **`docker-compose.yml` ran `rq worker aether`**, a subprocess with no tenant
   context, so `execute_quantum_job` could not see the job row it was handed —
   RLS filtered it out and the worker reported a job that exists as missing. The
   worker now runs `python -m app.worker`.
2. **The worker's tenant lookup was circular.** `execute_quantum_job` read the job
   first and bound the tenant afterwards; with no context bound, `jobs` is empty,
   so it raised. There is no way for a context-less session to discover a tenant:
   `users` carries `tenant_id` but has a read policy of its own. The tenant now
   travels with the job as an RQ argument — the API already knows it — and is
   bound before the row is read. It is an id, not a credential: the row is still
   filtered by RLS once bound.

A third fix belongs to the same chain: `enqueue()` recorded the RQ id on a row it
could not see, silently, and `submit` bound the tenant outside a transaction, so
the runner's commit ended it. Both are bound explicitly now.

## Queue mode

`docker-compose.yml` sets `RUN_JOBS_INLINE: "false"` on the backend, because a
worker sitting beside the API would otherwise never receive anything — the
default (`run_jobs_inline = true`) executes jobs inside the API process so the
stack also works with no Redis at all.

## Caveats

- Docker Desktop needs ~3.3 GB free on `C:`. The first attempt failed with
  `not enough disk space to install: need 3265 MiB, only 1412 MiB available`.
- If a local `uvicorn` is already bound to `127.0.0.1:8000`, it wins over the
  container for loopback requests: the container answers on `0.0.0.0:8000` and
  `::`, and the host's own listener on `127.0.0.1` takes precedence. Stop the
  local server, or use a different port.
- `aether-sandbox:latest` is not built by `docker compose`; build it first
  (`docker build -t aether-sandbox:latest backend/sandbox`). The
  `sandbox-runner` sidecar mounts the host `/var/run/docker.sock` and runs as
  root so it can create the disposable sandbox containers. Only it has socket
  access and it publishes no port; the backend delegates over
  `SANDBOX_RUNNER_URL`, has no socket mount, and fails closed with 503 if the
  runner, Docker daemon or image is unavailable. On a host API (no
  `SANDBOX_RUNNER_URL`) the backend invokes the Docker CLI directly and needs
  its own daemon access. See `LIMITATIONS.md` §1.
