# Aether

AI quantum research assistant and hybrid experimentation platform.

**Aether does not claim quantum advantage without measurement.** Every quantum run
is preceded by a classical baseline and a deterministic constraint decision, and
every finished experiment produces an immutable, hashed evidence record.

---

## Where things stand

| Phase | Status |
|---|---|
| **0 — Decision & evidence contract** | Done. Design note, pure modules, 62 tests |
| **1 — Foundation: auth, tenancy, schema, Compose** | Done and verified against PostgreSQL 16. API, models, migration with RLS, 126 tests |
| 2 — AI assistant with RAG | Not started |
| 3 — Controlled execution sandbox + Aer adapter | Not started |
| 4 — Experiment pipeline (RQ workers) | Partly: baseline runs inline, quantum job is queued but no worker consumes it |
| 5 — Evidence finalization + UI | Not started |
| 6 — Validation suite | Partly: isolation and no-bypass tests exist |

## Layout

```
aether/
├── DECISION_AND_EVIDENCE.md      # normative contract for decisions and evidence
├── docker-compose.yml            # postgres(pgvector) + redis + migrate + backend + worker
├── infra/init/01_app_role.sql    # the non-owner role RLS depends on
├── demo.py                       # end-to-end decision + evidence record
└── backend/
    ├── alembic/versions/0001_initial.py   # schema, RLS, immutability triggers
    ├── app/
    │   ├── api/          # auth, experiments, evidence, settings, deps
    │   ├── core/         # config, database (tenant session), security (JWT/bcrypt)
    │   ├── models/       # SQLAlchemy models for every entity in PROJECT.md §8
    │   ├── schemas/      # Pydantic request/response models
    │   └── services/     # decision_engine, evidence, baseline, experiments, policies
    └── tests/            # 85 unit + 41 integration (RLS, triggers, API)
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
cd backend && ../.venv/Scripts/python.exe -m pytest tests -q   # 85 passed, 41 skipped
```

### Integration tests (needs PostgreSQL)

The isolation tests only mean something against a real database with RLS applied:

```sh
export AETHER_TEST_DATABASE_URL=postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test
cd backend && ../.venv/Scripts/python.exe -m pytest tests -q   # 126 passed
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

- **No RQ worker yet.** An approved quantum job is queued and visible via
  `/experiments/{id}/jobs`, but nothing consumes it. That is Phase 4.
- **Baseline runs inline** on submit. It is fast for ≤16 vertices; it moves to RQ
  with the rest of the pipeline.
- **No pilot execution**, so an experiment submitted without a `quality_estimate`
  comes back `INCONCLUSIVE` with `I_NO_PILOT`. That is the contract working, not a
  bug.
- **The exact MaxCut solver is brute force** over 2^n assignments. Fine at n ≤ 16;
  it is not a general solver.
- **pgvector is not installed** on the local PostgreSQL, so the RAG table falls
  back to a `TEXT` embedding column and cannot do vector search. Irrelevant until
  Phase 2; `docker compose` uses the `pgvector/pgvector:pg16` image, which has it.
- **Docker is not installed** here, so `docker-compose.yml` has not been run
  end to end. Its shape is verified only in that the migration it invokes works
  against a local server.
