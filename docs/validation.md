# Phase 6 — Validation

`PROJECT.md` §16 makes three properties the gate on the MVP:

> Cross-tenant access blocked, rejected jobs never execute, evidence is immutable.

`backend/tests/test_validation.py` asserts each of them as a property, names the
spec clause it defends, and is run together with the rest of the suite:

```sh
cd backend
AETHER_TEST_DATABASE_URL="postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test" \
  ../.venv/Scripts/python.exe -m pytest -q
```

Without `AETHER_TEST_DATABASE_URL` the database-backed tests skip and the rest
still run, so the suite is useful on a machine with no PostgreSQL.

## What each gate covers

| Gate | Tests | What would have to break |
|---|---|---|
| **Cross-tenant access blocked** | reads return nothing for the tenant; **every** table with a `tenant_id` is swept, read from the catalogue rather than a hard-coded list; every such table must have RLS enabled; the API returns 404 for another tenant's experiment | a new tenant-scoped table shipped without a policy; RLS enabled but not forced; a route that forgets to bind the tenant |
| **Rejected jobs never execute** | eight rejection paths (qubits, depth, shots ×2, cost, runtime, quality, ineligible backend) each assert `may_queue_quantum_job is False` and that `require_approval` raises; the database `CHECK` refuses a quantum job with no approval; an end-to-end submission of an over-limit candidate leaves no quantum job behind | the application guard being bypassed by a bug — the `CHECK` and the trigger still hold |
| **Evidence is immutable** | a finalized record cannot be updated or deleted; a record cannot be created already `FINALIZED` without both hashes; decisions are append-only | the immutability trigger being dropped or narrowed to `UPDATE OR DELETE` |

Beyond the three gates the file checks the constraint matrix in both directions
(every hard constraint can reject **and** can pass), that soft constraints never
reject on their own, that the platform ceilings are the documented numbers, that
evaluation is deterministic and order-independent, and that beating an exact
baseline is reported as an integrity violation rather than a result.

## Why the schema is rebuilt here

`test_validation.py` drops and recreates the schema in its own module-scoped
fixture instead of reusing the one in `test_rls.py`. Two modules sharing one
module-scoped schema race when they run in either order, and a safety suite whose
result depends on test ordering is worth nothing.

## Current result

```
285 passed, 6 skipped
```

Run against PostgreSQL 16 on `localhost:5433`. The six skips are the
sandbox-container tests; with an `aether-sandbox:latest` image available all
291 pass. Without `AETHER_TEST_DATABASE_URL` the database-backed tests skip;
without the sandbox image the Docker-backed tests skip.

## What is not covered

See `docs/LIMITATIONS.md`. `tests/test_sandbox.py` covers the sandbox contract:
the `docker run` command carries every isolation flag, missing Docker/image
fails closed instead of falling back to the host, real container runs enforce
non-root/read-only/no-network/timeout behavior, runner-sidecar delegation works
and an unreachable runner fails closed, and the API enforces tenant ownership
and `unvalidated → validated/failed` status transitions. It does not prove that
sandboxed code is scientifically correct.

In Docker Compose the `sandbox-runner` sidecar is the only container with the
host Docker socket and no published port; the backend talks to it over the
private compose network. The runner endpoint has no authentication beyond that
network isolation; if it is exposed beyond the compose network, add an auth
layer.
