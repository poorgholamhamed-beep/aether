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
| 3 — Controlled execution sandbox + Aer adapter | Done. Aer adapter and hardware-backend refusal, plus a container sandbox that runs Python artifacts with no network, read-only root, dropped capabilities, non-root user and resource limits; in Docker Compose the API delegates to an internal `sandbox-runner` sidecar and refuses with 503 when the runner, Docker or image is unavailable |
| **4 — Experiment pipeline** | Done. submit → exact baseline → decision → approved quantum run → comparison, inline by default; the RQ path exists in `app/worker.py` |
| **5 — Evidence finalization + UI** | Done. SHA-256 hash chain with `verify_record()`, single-file UI showing decisions, findings, comparison and the chain |
| **6 — Validation** | Done. `tests/test_validation.py` asserts the three MVP gates as properties; limitations written up in `docs/LIMITATIONS.md` |
| **6b — `audit_log` RLS** | Done. Migration 0002 enables RLS + FORCE on `audit_log`, adds per-tenant SELECT and INSERT policies; 8 new tests in `test_rls.py`; gap closed in `docs/LIMITATIONS.md` §4 |
| **7 — Learning advisor** | In progress. Historical-average and offline contextual-bandit candidates use synthetic-only data and held-out evaluation; no live experiment integration or model activation |

329 tests cover the platform. Without a database, 232 pass and 105 skip; against
PostgreSQL 16, 304 pass and 6 skip (sandbox-container tests require the
`aether-sandbox:latest` Docker image). No xfail markers remain.
`docs/test-report.md` is an independent validation report over the scientific
contract and the technical surface. See `docs/validation.md` for what each gate
covers and `docs/LIMITATIONS.md` for what the system deliberately does not do.

### Phase 7 boundary

The advisor recommends candidate settings only; it does not create quality,
cost, or runtime evidence, edit constraints, approve experiments, or queue
quantum jobs. The initial implementation ranks historically observed configurations
by mean reward and resolves ties deterministically from the supplied seed. Its
action space is limited to `depth`, `shots`, and the already-supported Aer backend;
optimizer and initial-parameter strategies remain unsupported until the execution
runner implements them. Advisor features are numeric and allow-listed so names,
notes, source code, and other free text cannot enter advisor features. A synthetic
data worker now generates seeded MaxCut samples over four supported QAOA settings,
stores a versioned reward-policy description, and hashes the canonical dataset.
The offline trainer fits a per-action ridge contextual bandit using allow-listed
numeric features, splits by graph instance to prevent train/hold-out leakage, and
reports held-out reward against the historical-average and seeded-random baselines.
The cost/runtime terms are synthetic dimensionless proxies, not USD or seconds;
these metrics are not quality/cost/runtime evidence. A performance-gate pass still
leaves the candidate inactive: model registry, full
regression gate, and administrative approval are not implemented. The decision
engine remains unchanged and the sole experiment approval authority.

Run the generator and trainer from `backend/`:

```sh
python -m app.workers.generate_training_data \
  --instances 12 --seed 7 --output ../artifacts/phase7-training.json
python -m app.workers.train_advisor \
  --input ../artifacts/phase7-training.json \
  --output ../artifacts/phase7-advisor-candidate.json --seed 23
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
│   ├── docker.md                 # the container stack, and what it proved
│   ├── test-report.md            # independent validation report
│   ├── validation.md             # the three MVP gates and their tests
│   └── local-postgres.md         # local setup and the defects it exposed
├── frontend/index.html           # single file, no build step
└── backend/
    ├── alembic/versions/0001_initial.py   # schema, RLS, immutability triggers
    ├── alembic/versions/0002_audit_log_rls_read_policy.py  # audit_log RLS (migration 0002)
    ├── app/
    │   ├── api/          # auth, experiments, evidence, settings, deps
    │   ├── core/         # config, database (tenant session), security (JWT/bcrypt)
    │   ├── models/       # SQLAlchemy models for every entity in PROJECT.md §8
    │   ├── schemas/      # Pydantic request/response models
    │   ├── seed/         # the shared documentation corpus
    │   ├── services/     # decision_engine, evidence, advisor, baseline, retrieval, assistant, quantum, sandbox
    │   └── workers/      # quantum job worker, synthetic data generator and offline advisor trainer
    ├── sandbox/Dockerfile # disposable Python + Qiskit execution image
    └── tests/            # 329 tests: unit, integration, isolation, validation, sandbox, advisor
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
.venv/Scripts/python.exe -m pip install -r backend/requirements-dev.txt
cd backend && ../.venv/Scripts/python.exe -m pytest tests -o addopts="" -q   # 232 passed, 105 skipped
```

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
cd backend && ../.venv/Scripts/python.exe -m pytest tests -o addopts="" -q   # 304 passed, 6 skipped (needs PostgreSQL + sandbox image)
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
brand-new tenant. `audit_log` gained a per-tenant SELECT and INSERT policy in
migration 0002, closing the gap noted in `docs/LIMITATIONS.md` §4.

Local PostgreSQL setup and the defects the database run uncovered are documented in
[docs/local-postgres.md](docs/local-postgres.md).

## Known gaps (deliberate, tracked)

- **Sandbox requires Docker and supports Python only.** The API spawns disposable
  containers from `aether-sandbox:latest` with no network, read-only rootfs,
  dropped capabilities, non-root user and resource limits. In `docker-compose.yml`
  the backend delegates to the internal `sandbox-runner` sidecar, the only
  service mounting `/var/run/docker.sock`; the backend has the Docker CLI but no
  socket mount, and the runner publishes no port. Execution output is returned
  to the caller but not persisted on the artifact row; see `docs/LIMITATIONS.md`
  §1.
- **No RQ worker running.** Jobs execute inline by default
  (`run_jobs_inline = true`) so the API works with no Redis; `app/worker.py`
  holds the queue path, which has not been run under load.
- **No pilot execution**, so an experiment submitted without a `quality_estimate`
  comes back `INCONCLUSIVE` with `I_NO_PILOT`. That is the contract working, not a
  bug.
- **The exact MaxCut solver is brute force** over 2^n assignments. Fine at n ≤ 16;
  it is not a general solver.
- **pgvector is not installed** on the local PostgreSQL, so the RAG table falls
  back to a `TEXT` embedding column and retrieval is lexical (BM25) rather than
  vector. `docker compose` uses the `pgvector/pgvector:pg16` image, which has it.
- **The assistant runs without a language model** unless `LLM_API_KEY` is set.
  Without it, answers are quotations from the corpus — grounded and cited, but not
  explanatory.
- **The compose stack is a local development setup.** It has been verified end
  to end on Docker Desktop 29.10.1 (`docs/docker.md`), including the
  `sandbox-runner` sidecar, but it publishes development ports, uses development
  secrets and is not a production deployment.
