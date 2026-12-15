# Local PostgreSQL for integration tests

The suite needs a real PostgreSQL because the isolation guarantees live in the
database (Row Level Security, triggers, CHECK constraints), not in Python.

## What is installed here

PostgreSQL 16 was installed with `winget install PostgreSQL.PostgreSQL.16` and
listens on **port 5433** (5432 was already taken). The superuser password is
`aether_dev_pg`.

```sh
export PGPASSWORD=aether_dev_pg
PSQL="/c/Program Files/PostgreSQL/16/bin/psql.exe"
```

## One-time setup

```sh
"$PSQL" -h localhost -p 5433 -U postgres -c "CREATE DATABASE aether_test;"
"$PSQL" -h localhost -p 5433 -U postgres -d aether_test -c \
  "CREATE ROLE aether_app LOGIN PASSWORD 'aether_app' NOSUPERUSER NOBYPASSRLS;"
```

The test fixtures create the schema and the policies themselves; there is no need
to run Alembic against `aether_test`.

## Run the suite

```sh
cd backend
AETHER_TEST_DATABASE_URL="postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test" \
  ../.venv/Scripts/python.exe -m pytest tests -q
```

Expected: **285 passed, 6 skipped**. The six skips are the sandbox-container
tests, which need the `aether-sandbox:latest` image. Without the variable the
suite still runs and reports `194 passed, 97 skipped`.

## Verifying the migration itself

The integration tests build the schema from the SQLAlchemy models, so they do not
prove the Alembic migration works. Check that separately:

```sh
"$PSQL" -h localhost -p 5433 -U postgres -c "CREATE DATABASE aether_migrate;"
cd backend
DATABASE_URL="postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_migrate" \
  ../.venv/Scripts/python.exe -m alembic upgrade head
```

Then grant the application role and exercise the API against it:

```sh
"$PSQL" -h localhost -p 5433 -U postgres -d aether_migrate -c \
  "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO aether_app;
   GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO aether_app;
   GRANT USAGE ON SCHEMA public TO aether_app;
   GRANT EXECUTE ON FUNCTION auth_lookup_user_candidates(text) TO aether_app;"
```

Migration 0003 creates `auth_lookup_user_candidates` as `SECURITY DEFINER` so
login can resolve an email before a tenant context exists. Run Alembic as a
superuser or `BYPASSRLS` role (`postgres` here), not as `aether_app`: the
function must be owned by a role that can read `users` past `FORCE ROW LEVEL
SECURITY`.

## pgvector

The installed PostgreSQL has **no pgvector extension**, so the migration falls
back to a `TEXT` embedding column and the RAG table cannot do vector search. That
is fine for Phases 0–1, which never touch it. Before Phase 2, install pgvector
(`docker compose` uses `pgvector/pgvector:pg16`, which has it) or build it for this
server.

## Two bugs this database found

Both were invisible to the model-based tests and would have shipped:

1. **`infinite recursion detected in policy for relation "users"`** — the
   registration escape clause was `NOT EXISTS (SELECT 1 FROM users ...)` inside a
   policy *on* `users`. Replaced with a `SECURITY DEFINER` function
   `tenant_has_users(uuid)`.
2. **`SET LOCAL` is transaction-scoped.** After `session.commit()` the tenant
   context is gone, so `session.refresh(experiment)` hit the RLS policy with no
   context and read nothing. Every post-commit read now re-binds the tenant.

A third was found by the direct-database tests: the evidence immutability trigger
was declared `BEFORE UPDATE OR DELETE`, so it never fired on INSERT — a record
could be created straight into `FINALIZED` with null hashes.
