# Aether

AI quantum research assistant and hybrid experimentation platform.

**Aether does not claim quantum advantage without measurement.** Every quantum run
is preceded by a classical baseline and a deterministic constraint decision, and
every finished experiment produces an immutable, hashed evidence record.

---

## Where things stand

| Phase | Status |
|---|---|
| **0 — Decision & evidence contract** | Done. Design note, pure modules |
| **1 — Foundation: auth, tenancy, schema** | Done and verified against PostgreSQL 16 |
| **2 — AI assistant with RAG** | Done. BM25 retrieval over a seeded Qiskit corpus, answers that cite every claim and refuse when unsupported, conversation storage, versioned code artifacts |
| **3 — Controlled execution sandbox + Aer adapter** | Done. Aer adapter and hardware-backend refusal, plus a container sandbox that runs Python artifacts with no network, read-only root, dropped capabilities, non-root user and resource limits; in Docker Compose the API delegates to an internal `sandbox-runner` sidecar and refuses with 503 when the runner, Docker or image is unavailable |
| **4 — Experiment pipeline** | Done. submit → exact baseline → decision → approved quantum run → comparison, inline by default; the RQ path exists in `app/worker.py` |
| **5 — Evidence finalization + UI** | Done. SHA-256 hash chain with `verify_record()`, single-file UI showing decisions, findings, comparison and the chain |
| **6 — Validation** | Done. `tests/test_validation.py` asserts the three MVP gates as properties; limitations written up in `docs/LIMITATIONS.md` |
| **6b — `audit_log` RLS** | Done. Migration 0002 enables RLS + FORCE on `audit_log`, adds per-tenant SELECT and INSERT policies; migration 0003 adds `auth_lookup_user_candidates` SECURITY DEFINER function so login works under FORCE RLS; 8 new tests in `test_rls.py` |
| **7 — Learning advisor and monitored execution** | In progress. Live QAOA monitoring is complete. The 120-graph synthetic held-out evaluation passed its performance gate; its candidate remains inactive pending regression review and administrative approval |

The latest backend unit-mode run at this revision was **262 passed, 118 skipped**
(380 collected). Skips include PostgreSQL integration tests, which require
`AETHER_TEST_DATABASE_URL`, and sandbox-container tests, which require the
`aether-sandbox:latest` image. No xfail markers remain; run the suite with the
services available before treating the integration gates as passed.
`docs/test-report.md` is an independent validation report over the scientific
contract and the technical surface. See `docs/validation.md` for what each gate
covers and `docs/LIMITATIONS.md` for what the system deliberately does not do.

### Phase 7 boundary

The advisor recommends candidate settings only; it does not create quality,
cost, or runtime evidence, edit constraints, approve experiments, or queue
quantum jobs. The initial implementation ranks historically observed configurations
by mean reward and resolves ties deterministically from the supplied seed. Its
recommendation action space remains limited to `depth`, `shots`, and the
already-supported Aer backend; it does not select optimizer strategies. Advisor
features are numeric and allow-listed so names, notes, source code, and other free
text cannot enter advisor features. A synthetic data worker generates seeded MaxCut
samples over four supported QAOA settings, stores a versioned reward-policy
description, and hashes the canonical dataset. The offline trainer fits a per-action
ridge contextual bandit, splits by graph instance to prevent train/holdout leakage,
and reports held-out reward against the historical-average and seeded-random
baselines. The cost/runtime terms are synthetic dimensionless proxies, not USD or
seconds. The 120-graph held-out run compared 30 unseen graphs against both baselines
and cleared its improvement gate. The candidate remains inactive. Its regression
suite is unrun, and administrative approval is still required. The decision engine
remains unchanged and the sole experiment approval authority. See
[the held-out evaluation record](docs/held-out-evaluation.md) for seeds, hashes,
split sizes, and aggregate metrics.

### Live QAOA monitor and bounded search

Quantum runs may opt in to `candidate.optimizer` with
`{"algorithm":"coordinate_pattern_search_v1","max_evaluations":8,"initial_step":0.25}`.
The total evaluation cap is 3–12 circuit evaluations, **including** a fresh,
independently seeded final validation. Search requires `depth >= 1` and at most
4,096 shots per evaluation. Missing `candidate.optimizer` preserves the fixed
angle schedule and one-circuit behavior. Cost/runtime estimates supplied per
circuit are multiplied by the configured cap before the unchanged deterministic
decision gate; this feature does not approve or activate a candidate.

The monitor uses the existing PostgreSQL and Redis services — no new broker or
tracking service. Every full evaluation snapshot (expected cut, optional ratio to
an exact positive baseline, shots, and complete gamma/beta vectors) is committed to
the append-only `optimizer_run_events` table before best-effort publish to the
existing Redis Pub/Sub channel. Each circuit first commits an `evaluation_started`
reservation. Reservations count against the configured 3–12 evaluation cap across
worker retries, so retries cannot exceed the approved cost estimate. Per-job
sequence numbers and per-attempt idempotency keys support ordering and safe retries.
Full vectors are retained for exact run reproduction; no pruning or snapshot
sampling is currently applied.

Each WebSocket event uses the versioned `1.0` envelope below. Fields not applicable
to a given event are `null`. `evaluation_started` reserves an ordinal before the
circuit runs; `evaluation` events carry full angle vectors for exact reproduction.

```json
{
  "version": "1.0",
  "run_id": "<quantum-job-id>",
  "sequence": 12,
  "event_type": "evaluation",
  "evaluation": 4,
  "expected_cut": 3.25,
  "approximation_ratio": 0.81,
  "shots": 1024,
  "gamma": [0.42, 1.12],
  "beta": [0.19, 0.61],
  "timestamp": "2026-12-16T00:00:00+00:00",
  "status": "RUNNING"
}
```

Routes (under the configured API prefix, `/api/v1` by default):

- `POST /experiments/{experiment_id}/jobs/{job_id}/stream-ticket` — issues a
  60-second, job-scoped ticket for a researcher-or-higher role.
- `GET /experiments/{experiment_id}/jobs/{job_id}/events?after_sequence=0&limit=100`
  — returns durable history; page size capped at 500, older pages via `before_sequence`.
- `WS /ws/jobs/{job_id}` — accepts `{"type":"auth","ticket":"…","last_sequence":0}`.
  Server rechecks the active user, tenant, experiment, and quantum job, subscribes
  before replay, and closes on terminal status or disconnect. Clients reconnect with
  their last sequence; gaps are recovered from Postgres.

Run the generator and trainer from `backend/`:

```sh
python -m app.workers.generate_training_data \
  --instances 12 --seed 7 --output ../artifacts/training-data.json
python -m app.workers.train_advisor \
  --input ../artifacts/training-data.json \
  --output ../artifacts/advisor-candidate.json --seed 23
```

## Layout

```
aether/
├── DECISION_AND_EVIDENCE.md      # normative contract for decisions and evidence
├── docker-compose.yml            # postgres(pgvector) + redis + migrate + sandbox-runner + backend + worker
├── infra/init/01_app_role.sql    # the non-owner role RLS depends on
├── artifacts/                    # retained synthetic datasets and inactive advisor candidates
├── demo.py                       # end-to-end decision + evidence record
├── docs/
│   ├── LIMITATIONS.md            # what this build does not do, and why
│   ├── held-out-evaluation.md    # Phase 7 120-graph offline evaluation record
│   ├── docker.md                 # the container stack, and what it proved
│   ├── test-report.md            # independent validation report
│   ├── validation.md             # the three MVP gates and their tests
│   └── local-postgres.md         # local setup and the defects it exposed
├── frontend/index.html           # static UI; no build step
├── frontend/optimizer-monitor.js # bounded monitor state and event validation
└── backend/
    ├── alembic/versions/
    │   ├── 0001_initial.py                     # schema, RLS, immutability triggers
    │   ├── 0002_audit_log_rls_read_policy.py   # audit_log RLS read + write policies
    │   ├── 0003_auth_user_lookup.py            # SECURITY DEFINER login function
    │   └── 0004_optimizer_run_events.py        # durable optimizer event stream
    ├── app/
    │   ├── api/          # auth, experiments, evidence, settings, optimizer stream, deps
    │   ├── core/         # config, database (tenant session), security (JWT/bcrypt)
    │   ├── models/       # SQLAlchemy models for every entity
    │   ├── schemas/      # Pydantic request/response models
    │   ├── seed/         # the shared documentation corpus
    │   ├── services/     # decision_engine, evidence, advisor, optimizer_events, baseline, retrieval, assistant, quantum, sandbox
    │   └── workers/      # quantum job worker, synthetic data generator and offline advisor trainer
    ├── sandbox/Dockerfile # disposable Python + Qiskit execution image
    └── tests/            # unit, integration, isolation, validation, sandbox, advisor, optimizer-db, worker
```

## Run it

### With Docker (full stack)

```sh
cp .env.example .env          # set JWT_SECRET
docker compose up --build     # migrates, then serves http://localhost:8000/docs
```

### Locally (unit tests; database-backed tests skip without PostgreSQL)

```sh
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r backend/requirements-dev.txt   # Windows
cd backend && ../.venv/Scripts/python.exe -m pytest tests -o addopts="" -q
```

### Sandbox image (artifact execution)

```sh
docker build -t aether-sandbox:latest backend/sandbox
```

Artifact execution requires this image and a reachable Docker daemon or sandbox
runner; without them, `POST /api/v1/assistant/conversations/{id}/artifacts/{artifact_id}/execute`
returns 503 and leaves the artifact `unvalidated`. In Docker Compose, the backend
delegates to the internal `sandbox-runner` sidecar via `SANDBOX_RUNNER_URL`; only
that sidecar mounts `/var/run/docker.sock` (it publishes no port outside the compose
network), while the backend has the Docker CLI but no socket mount.

### Integration tests (needs PostgreSQL)

The isolation tests only mean something against a real database with RLS applied:

```sh
export AETHER_TEST_DATABASE_URL=postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test
cd backend && ../.venv/Scripts/python.exe -m pytest tests -o addopts="" -q
```

In queue mode, an approved job is committed before Redis dispatch. If delivery
cannot be confirmed, the response says so and the job remains `QUEUED`; after the
queue is available, a researcher can retry the same job with
`POST /api/v1/experiments/{experiment_id}/jobs/{job_id}/retry`. The endpoint is
tenant-scoped and only dispatches the original job while it is still queued and
backed by its persisted `APPROVED` decision. The stable RQ ID is committed before
contacting Redis, and a Redis lock makes concurrent retries reuse an active queue
item rather than creating another execution—even if the first delivery's
acknowledgement was lost. A terminal RQ item paired with a still-queued Aether row
is reported for manual reconciliation rather than automatically run again.

## The contract in one screen

```
validate (structural)  ──fail──▶ invalid
        │
        ▼
hard constraints       ──fail──▶ REJECTED      (terminal — no job can be queued)
        │ pass
        ▼
evidence sufficiency   ──weak──▶ INCONCLUSIVE  (documented deferral, not a failure)
        │ sufficient
        ▼
APPROVED ──▶ quantum job (only through require_approval)
```

Three independent guards keep that true:

1. `decision_engine.require_approval()` — application level.
2. A `CHECK` constraint on `jobs`: `type <> 'quantum' OR approval_decision_id IS NOT NULL`.
3. A `BEFORE UPDATE OR DELETE` trigger on `evidence_records` that refuses to touch a
   finalized record.

## Tenant isolation

Row Level Security is enabled **and forced** on every tenant-scoped table, with the
policy comparing `tenant_id` to `current_setting('app.current_tenant')`. Two details
matter and are easy to get wrong:

- The application connects as `aether_app`, **not** the table owner. PostgreSQL
  skips RLS for a table's owner, so running as the owner silently disables every
  policy.
- The tenant context is bound with `SET LOCAL`, so it resets on commit and cannot
  leak across pooled connections. A missing context matches no rows.

`users` has a narrow extra clause so registration can insert the first row of a
brand-new tenant. `audit_log` gained a per-tenant SELECT and INSERT policy in
migration 0002, closing the gap noted in `docs/LIMITATIONS.md` §4. Migration 0003
adds a `SECURITY DEFINER` login function so the app role can resolve user candidates
by email without widening the users RLS policy.

Local PostgreSQL setup and the defects the database run uncovered are documented in
[docs/local-postgres.md](docs/local-postgres.md).

## Known gaps (deliberate, tracked)

- **Sandbox requires Docker and supports Python only.** The API spawns disposable
  containers from `aether-sandbox:latest` with no network, read-only rootfs,
  dropped capabilities, non-root user and resource limits. In `docker-compose.yml`
  the backend delegates to the internal `sandbox-runner` sidecar, the only service
  mounting `/var/run/docker.sock`; the backend has the Docker CLI but no socket
  mount, and the runner publishes no port. Execution output is returned to the
  caller but not persisted on the artifact row; see `docs/LIMITATIONS.md` §1.
- **No RQ worker running.** Jobs execute inline by default (`run_jobs_inline = true`)
  so the API works with no Redis; `app/worker.py` holds the queue path, which has
  not been run under load. Inline mode cannot stream live optimizer events during execution.
- **No pilot execution**, so an experiment submitted without a `quality_estimate`
  comes back `INCONCLUSIVE` with `I_NO_PILOT`. That is the contract working, not a bug.
- **The exact MaxCut solver is brute force** over 2^n assignments. Fine at n ≤ 16;
  it is not a general solver.
- **pgvector is not installed** on the local PostgreSQL, so the RAG table falls back
  to a `TEXT` embedding column and retrieval is lexical (BM25) rather than vector.
  `docker compose` uses the `pgvector/pgvector:pg16` image, which has it.
- **The assistant runs without a language model** unless `LLM_API_KEY` is set.
  Without it, answers are quotations from the corpus — grounded and cited, but not
  explanatory.
- **The compose stack is a local development setup.** It has been verified end to
  end on Docker Desktop 29.10.1 (`docs/docker.md`), including the `sandbox-runner`
  sidecar, but it publishes development ports, uses development secrets and is not
  a production deployment.
