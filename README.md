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
| **2 — AI assistant with RAG** | Done. BM25 retrieval over the seeded Qiskit corpus remains the default; optional pgvector retrieval is under P3 evaluation |
| 3 — Controlled execution sandbox + Aer adapter | Done. Aer adapter and hardware-backend refusal, plus a container sandbox that runs Python artifacts with no network, read-only root, dropped capabilities, non-root user and resource limits; in Docker Compose the API delegates to an internal `sandbox-runner` sidecar and refuses with 503 when the runner, Docker or image is unavailable |
| **4 — Experiment pipeline** | Done. submit → exact baseline → decision → approved quantum run → comparison, inline by default; the RQ path exists in `app/worker.py` |
| **5 — Evidence finalization + UI** | Done. SHA-256 hash chain with `verify_record()`, single-file UI showing decisions, findings, comparison and the chain |
| **6 — Validation** | Done. `tests/test_validation.py` asserts the three MVP gates as properties; limitations written up in `docs/LIMITATIONS.md` |
| **7 — Learning advisor and monitored execution** | In progress. Live QAOA monitoring is complete. The 120-graph synthetic held-out evaluation passed its performance gate, and regression checks pass. The multi-seed evaluation is implemented but has not been run; the candidate remains inactive pending that evaluation and administrative approval |

The latest backend unit-mode run on the P3 branch reports **303 passed, 115 skipped**
(418 collected). Most skips require PostgreSQL; six require the `aether-sandbox:latest`
image. PostgreSQL and Docker integration checks have not run for this worktree. The
frontend suite reports 10 passed. `docs/test-report.md` is an
independent validation report over the scientific contract and the technical
surface. See `docs/validation.md` for what each gate covers and
`docs/LIMITATIONS.md` for what the system deliberately does not do.
The audited development map is [docs/development-priorities.md](docs/development-priorities.md);
it records branch status, evidence, and outstanding release gates.

### Phase 7 boundary

The advisor recommends candidate settings only; it does not create quality,
cost, or runtime evidence, edit constraints, approve experiments, or queue
quantum jobs. The initial implementation ranks historically observed configurations
by mean reward and resolves ties deterministically from the supplied seed. Its
recommendation action space remains limited to `depth`, `shots`, and the already-supported Aer backend;
it does not select optimizer strategies. Advisor features are numeric and allow-listed so names,
notes, source code, and other free text cannot enter advisor features. A synthetic
data worker now generates seeded MaxCut samples over four supported QAOA settings,
stores a versioned reward-policy description, and hashes the canonical dataset.
The offline trainer fits a per-action ridge contextual bandit using allow-listed
numeric features, splits by graph instance to prevent train/hold-out leakage, and
reports held-out reward against the historical-average and seeded-random baselines.
The cost/runtime terms are synthetic dimensionless proxies, not USD or seconds;
these metrics are not quality/cost/runtime evidence. The 120-graph held-out run
compared 30 unseen graphs against both baselines and cleared its improvement gate.
Feature validation, malformed artifact, reproducibility, inactive-by-default, and
approval-boundary regression checks pass. The candidate remains inactive. The
predeclared multi-seed matrix and administrative approval are still outstanding.
The decision engine remains unchanged and the sole
experiment approval authority. See
[the held-out evaluation record](docs/held-out-evaluation.md) for seeds, hashes,
split sizes, and aggregate metrics.

### External assistant-provider consent

When `LLM_API_KEY` is configured, assistant questions and tenant-scoped retrieved
passages are still sent to the external provider only after that tenant explicitly
opts in. Consent is tenant-scoped, defaults to off (including for existing tenants
after migration), and can be viewed at `GET /api/v1/assistant/provider-consent` or
changed by an admin/owner with `PUT /api/v1/assistant/provider-consent` and
`{"enabled":true|false}`. Changes are audited. Without consent, the assistant
continues with its extractive, cited fallback; a global API key does not override
the tenant's choice.

### Optional vector retrieval (disabled by default)

The API keeps BM25 as its default. Vector retrieval requires an explicit optional
build (`INSTALL_VECTOR_RETRIEVAL=true`) and runtime flag (`USE_VECTOR_RETRIEVAL=true`).
The Compose defaults keep both off. When enabled, embeddings run on CPU using the
pinned `sentence-transformers/all-MiniLM-L6-v2` revision. Runtime loads are cache-only;
the API has a persistent Hugging Face cache, but does not download a model at startup.
If pgvector is unavailable, model files are absent from the local cache, or
embeddings are stale, the request logs a warning and falls back to BM25. Fused
results retain the existing passage citation fields.

Run the bounded, offline comparison from `backend/` after installing the locked
optional extra. It uses only the 13 public seeded Qiskit passages and 20 fixed,
curated query labels. It reads no tenant evidence, makes no API request, and does not
load or activate the advisor. The predeclared acceptance gate requires hybrid MRR@3
to exceed BM25 by at least 0.05 without reducing recall@3.
The pinned CPU run passed: BM25 MRR@3 was 0.716667 with recall@3 of 0.80; hybrid
MRR@3 was 0.783333 with recall@3 of 0.90. The hybrid uplift was 0.066666. The
recorded query-level rankings, corpus/query hashes, and model revision are in
[`artifacts/retrieval-evaluation.json`](artifacts/retrieval-evaluation.json). This
small curated set is a gate check, not a production-quality claim.
An offline-cache rerun with Hugging Face network access disabled produced a
byte-identical report.

```sh
python -m pip install --require-hashes -r requirements.lock
python -m pip install --require-hashes -r requirements-vector.lock
python scripts/evaluate_retrieval.py --allow-download \
  --output ../artifacts/retrieval-evaluation.json
```

The download flag is required only to fetch the immutable model revision. Omit it
to require a previously cached model. Even a passing offline benchmark does not
enable vector retrieval; pgvector/RLS integration tests and review remain required.
The separate backfill command uses `AETHER_VECTOR_ADMIN_DATABASE_URL`, rejects the
`aether_app` role, and updates shared public documentation only. Do not backfill or
enable the runtime path until its database and review gates pass.

The multi-seed command writes an offline report and never activates a candidate:

```sh
cd backend
python -m app.workers.evaluate_advisor_matrix --output ../artifacts/advisor-matrix
```

### Live QAOA monitor and bounded search

Quantum runs may opt in to `candidate.optimizer` with
`{"algorithm":"coordinate_pattern_search_v1","max_evaluations":8,"initial_step":0.25}`.
The total evaluation cap is 3–12 circuit evaluations, **including** a fresh,
independently seeded final validation. Search requires `depth >= 1` and at most
4,096 shots per evaluation. Missing `candidate.optimizer` preserves the fixed
angle schedule and one-circuit behavior. Cost/runtime estimates supplied per
circuit are multiplied by the configured cap before the unchanged deterministic
decision gate; this feature does not approve or activate a candidate.

The monitor uses the existing PostgreSQL and Redis services—no new broker or
tracking service. Every full evaluation snapshot (expected cut, optional ratio to
an exact positive baseline, shots, and complete gamma/beta vectors) is committed to
the append-only `optimizer_run_events` table before best-effort publish to the
existing Redis Pub/Sub channel. Each circuit first commits an `evaluation_started`
reservation. Reservations count against the configured 3–12 evaluation cap across
worker retries, so retries cannot exceed the approved cost estimate. Per-job
sequence numbers and per-attempt idempotency keys support ordering and safe retries.
Full vectors are retained for exact run reproduction; no pruning or snapshot
sampling is currently applied. Retries append a new attempt. The browser keeps 500
live metric points and 100 live angle snapshots. It accumulates older pages on demand
up to 500 additional chart points and 100 additional angle snapshots. The chart
window is capped at 1,000 points and angle history at 200 snapshots.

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

- `POST /experiments/{experiment_id}/jobs/{job_id}/stream-ticket` issues a
  60-second, job-scoped ticket for a researcher-or-higher role.
- `GET /experiments/{experiment_id}/jobs/{job_id}/events?after_sequence=0&limit=100`
  returns durable history; page size is capped at 500, with older pages selected
  using `before_sequence`.
- `WS /ws/jobs/{job_id}` accepts an initial JSON message
  `{"type":"auth","ticket":"…","last_sequence":0}`. The server rechecks the
  active user, tenant, experiment, and quantum job, subscribes before replay, and
  closes on terminal status or client disconnect. Clients reconnect with their
  last sequence; duplicate events are ignored and gaps are recovered from Postgres.
  When an experiment has multiple quantum jobs, the UI defaults to the newest run
  and provides a selector. Switching runs closes the previous stream and clears its
  client-side chart state. Older pages accumulate on demand until exhausted or the
  bounded history window is full.

The static monitor uses Plotly 2.35.2 from a pinned CDN URL, so interactive charts
need browser network access; without the CDN, angle data, event state, and status
still work but charts are unavailable. To see live updates, run the existing Compose stack (which
already includes Postgres, Redis, and the RQ worker) or configure the standalone
backend with `RUN_JOBS_INLINE=false`, a reachable Redis instance, and a running
`python -m app.worker`. Inline mode is the default and blocks the submit response
until completion, so it cannot provide a live stream during execution. Apply
Alembic migrations through `0008_document_embedding_provenance` before deploying
the new backend. A production reverse proxy must permit WebSocket upgrades. Publisher logs
record job/event/sequence metadata; Redis fan-out failures are logged while the
already-committed durable event remains available for replay.

Run the generator and trainer from `backend/`:

```sh
python -m app.workers.generate_training_data \
  --instances 12 --seed 7 --output ../artifacts/training-data.json
python -m app.workers.train_advisor \
  --input ../artifacts/training-data.json \
  --output ../artifacts/advisor-candidate.json --seed 23
```

Its progress logs report instance/sample counts and the final dataset hash; they do
not log graph features or free text. Training logs report aggregate held-out
metrics and the candidate hash, not feature values or free text. The trainer accepts
only hash-verified synthetic datasets and writes a deterministic inactive candidate
artifact; it never writes to the database or modifies experiment decisions.

## Layout

```
aether/
├── DECISION_AND_EVIDENCE.md      # normative contract for decisions and evidence
├── docker-compose.yml            # postgres(pgvector) + redis + migrate + sandbox-runner + backend + worker
├── infra/init/01_app_role.sql    # the non-owner role RLS depends on
├── demo.py                       # end-to-end decision + evidence record
├── docs/
│   ├── LIMITATIONS.md            # what this build does not do, and why
│   ├── development-priorities.md # audited development map and release gates
│   ├── docker.md                 # the container stack, and what it proved
│   ├── test-report.md            # independent validation report
│   ├── validation.md             # the three MVP gates and their tests
│   └── local-postgres.md         # local setup and the defects it exposed
├── frontend/index.html           # static UI; no build step
├── frontend/optimizer-monitor.js  # bounded monitor state and event validation
└── backend/
    ├── alembic/versions/0001_initial.py   # initial schema, RLS, immutability triggers
    ├── alembic/versions/0004_optimizer_run_events.py # durable optimizer stream
    ├── alembic/versions/0005_p2_integrity.py # tenant integrity, uniqueness and refresh rotation
    ├── alembic/versions/0006_scientific_pilot.py # bounded opt-in pilot provenance
    ├── alembic/versions/0007_tenant_llm_consent.py # tenant opt-in for external assistant processing
    ├── alembic/versions/0008_document_embedding_provenance.py # optional retrieval provenance
    ├── app/
    │   ├── api/          # auth, experiments, evidence, settings, optimizer stream, deps
    │   ├── core/         # config, database (tenant session), security (JWT/bcrypt)
    │   ├── models/       # SQLAlchemy models for every entity in PROJECT.md §8
    │   ├── schemas/      # Pydantic request/response models
    │   ├── seed/         # the shared documentation corpus
    │   ├── services/     # decision_engine, evidence, advisor, baseline, retrieval, assistant, quantum, optimizer events, sandbox
    │   └── workers/      # quantum job worker, synthetic data generator and offline advisor trainer
    ├── sandbox/Dockerfile # disposable Python + Qiskit execution image
    └── tests/            # backend unit, integration, isolation, validation and sandbox tests
```

## Run it

### With Docker (full stack)

```sh
cp .env.example .env          # set JWT_SECRET
docker compose up --build     # migrates, then serves http://localhost:8000/docs
```

### Locally (unit tests only, no database needed)

```sh
python -m venv .venv
# Linux/macOS: .venv/bin/python -m pip install --require-hashes -r backend/requirements-dev.lock
# Windows:     .venv\Scripts\python.exe -m pip install --require-hashes -r backend/requirements-dev.lock
cd backend
# Linux/macOS: ../.venv/bin/python -m pytest tests -o addopts="" -q
# Windows:     ..\.venv\Scripts\python.exe -m pytest tests -o addopts="" -q
# Latest recorded P3 unit-mode result: 303 passed, 115 skipped (418 collected)
```

From the repository root, run `node --test frontend/*.test.js` for monitor and
researcher workflow interaction tests.

### Sandbox image (artifact execution)

```sh
docker build -t aether-sandbox:latest backend/sandbox
```

Artifact execution requires this image and a reachable Docker daemon or
sandbox runner; without them,
`POST /api/v1/assistant/conversations/{id}/artifacts/{artifact_id}/execute`
returns 503 and leaves the artifact `unvalidated`. On the host the backend
invokes Docker directly. In Docker Compose, the backend delegates to the
internal `sandbox-runner` sidecar via `SANDBOX_RUNNER_URL`; only that sidecar
mounts `/var/run/docker.sock` (it publishes no port outside the compose
network), while the backend has the Docker CLI but no socket mount.

### Integration tests (needs PostgreSQL)

The isolation tests only mean something against a real database with RLS applied:

```sh
export AETHER_TEST_DATABASE_URL=postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test
cd backend && ../.venv/bin/python -m pytest tests -o addopts="" -q   # use ../.venv/Scripts/python.exe on Windows
```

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
brand-new tenant.

Local PostgreSQL setup and the defects the database run uncovered are documented in
[docs/local-postgres.md](docs/local-postgres.md).

## Known gaps (deliberate, tracked)

- **Sandbox requires Docker and supports Python only.** The API spawns disposable
  containers from `aether-sandbox:latest` with no network, read-only rootfs,
  dropped capabilities, non-root user and resource limits. Standard output and
  error share a 64 KiB retained-response cap. In `docker-compose.yml`
  the backend delegates to the internal `sandbox-runner` sidecar, the only
  service mounting `/var/run/docker.sock`; the backend has the Docker CLI but no
  socket mount, and the runner publishes no port. Execution output is returned
  to the caller but not persisted on the artifact row; see `docs/LIMITATIONS.md`
  §1.
- **Queued worker behavior has not been service-validated for this change.** Compose
  starts `app/worker.py` with `RUN_JOBS_INLINE=false`, while standalone settings
  default to inline mode. The reproducible queued-stream/reconnect check is
  `backend/scripts/compose_queue_stream_smoke.py`; confirm pickup and replay in
  Compose, and run the PostgreSQL-backed Redis-loss test, before relying on it.
- **Pilot execution is opt-in and simulator-only.** `POST /api/v1/experiments/{id}/pilot`
  is bounded to 2–16 nodes, depth 1–4, and 32–1,024 shots. It records pilot provenance
  separately, persists a typed estimate for normal submit-time decision evaluation,
  and never queues a full run. PostgreSQL-backed persistence tests have not run here.
- **The exact MaxCut solver is brute force** over 2^n assignments. Fine at n ≤ 16;
  it is not a general solver.
- **Vector retrieval remains disabled.** The normal unit-test run does not provide
  PostgreSQL, and this P3 worktree could not run the Compose/database checks.
  Compose uses `pgvector/pgvector:pg16`, but the vector migration, RLS-scoped query,
  and shared-document backfill still need service-backed validation before enabling
  `USE_VECTOR_RETRIEVAL`.
- **The assistant uses a language model only when `LLM_API_KEY` is set and that
  tenant has explicitly opted in.** Otherwise it returns extractive, cited
  answers; real-provider behavior remains unvalidated.
- **The compose stack is a local development setup.** It has been verified end
  to end on Docker Desktop 29.10.1 (`docs/docker.md`), including the
  `sandbox-runner` sidecar, but it publishes development ports, uses development
  secrets and is not a production deployment.
