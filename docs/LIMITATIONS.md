# Limitations

This document is part of Phase 6. It exists because a system that reports what it
cannot do is more useful than one that quietly guesses.

Everything below was verified against the code in this repository, not written
from the specification.

---

## 1. The execution sandbox needs Docker and supports Python only

Generated Python artifacts can be executed through
`POST /api/v1/assistant/conversations/{conversation_id}/artifacts/{artifact_id}/execute`.
The runner (`app/services/sandbox.py`) refuses to run if Docker or the sandbox
image is unavailable — the API returns 503 and the artifact stays `unvalidated`.
There is **no host `subprocess` fallback**.

Every run uses a disposable container with `--network none`, a read-only root
filesystem and a small `noexec` tmpfs at `/tmp`, `--cap-drop ALL`,
`no-new-privileges`, non-root user `10001:10001`, memory/swap/CPU/PID limits and
a wall-clock timeout. Source is streamed over stdin to `python -`; no host path
is mounted. On exit 0 the artifact becomes `validated`; a non-zero exit or
timeout marks it `failed`.

Remaining constraints:

- The API process must be able to reach a Docker daemon. On the host it calls
  the Docker CLI directly. In Docker Compose the API delegates execution over
  `SANDBOX_RUNNER_URL=http://sandbox-runner:9000` to the internal
  `sandbox-runner` sidecar, which is the only container mounting
  `/var/run/docker.sock`; the `backend` container has the Docker CLI but no
  socket mount. The runner has no published port and accepts only source code
  on `POST /run`, applying the fixed isolation command. It has no endpoint
  authentication of its own, relying on compose network isolation; if exposed
  beyond that network it would need an auth layer. Execution returns 503 when
  the runner, Docker daemon or image is unavailable.
- Only Python artifacts are supported; other languages return 422.
- Execution output is returned to the caller and status/exit metadata is written
  to `audit_log`, but output is not persisted on the artifact row.
- The image (`backend/sandbox/Dockerfile`) includes Qiskit and Qiskit Aer, but
  it is not built by `docker compose`; build it explicitly.
- A sandboxed run validates that the code executed cleanly under isolation; it
  does not prove the circuit's science is correct.

## 2. Retrieval is lexical, and the corpus is small

- Retrieval uses BM25 over a 13-passage corpus seeded from
  `app/seed/docs_qiskit.py`. It is not an index of the real Qiskit documentation.
- The vector column exists in the schema but **pgvector is not installed**, so no
  embedding-based retrieval runs. `settings.use_vector_retrieval` is `False` and
  nothing reads it yet.
- The support rule (a passage must score at least 35% of the best match *and*
  contain 45% of the question's content words) was tuned on this corpus. On a
  larger corpus those constants are the first thing that would need re-measuring.
- A question phrased in a way the corpus never uses — synonyms, non-English, or a
  concept the 13 passages do not cover — is refused rather than answered. That is
  the intended behaviour, but it makes the assistant feel narrower than it is.

## 3. The assistant has never been run against a real language model

- With no `LLM_API_KEY`, answers are quotations from the corpus. Grounded and
  cited, but not explanatory.
- The model path (`answer_with_model`) is exercised only against a stub client in
  the tests. It has not been run against OpenAI, Anthropic, or any provider, so
  its prompt, its token cost and its real-world citation behaviour are unverified.
- The rule that uncited sentences are dropped is tested; whether a real model
  produces good *cited* sentences at all is not.

## 4. `audit_log` RLS read policy — closed in migration 0002
`audit_log` now has RLS enabled and forced, with a SELECT policy that restricts
reads to the tenant's own rows and an INSERT policy that allows the app role to
write rows under a tenant context (login, register). No UPDATE or DELETE policy
exists: the `audit_log_append_only` trigger already blocks both; the absence of
a permissive policy is an extra defence layer.

No endpoint exposes audit rows to tenants yet — that remains future work — but
the policy is in place so it can be added safely. The isolation is covered by
`tests/test_rls.py` (`test_audit_log_*`).

## 5. The database is a local development instance, not a deployment

- PostgreSQL 16 runs on `localhost:5433` with a development password for the
  local test setup.
- `docker-compose.yml` is a local development stack, verified end to end on
  Docker Desktop 29.10.1 with the sandbox-runner sidecar (see
  `docs/docker.md`), but it uses development secrets, publishes ports to the
  host and is not a production deployment.
- The migration has been verified against a fresh database, but not against a
  production-grade one.
- No backup, no connection pooling under load, no TLS.

## 6. Quantum execution is a simulator, and only one backend

- Only Qiskit Aer is implemented. A hardware backend name is **refused**, never
  silently simulated (`app/services/quantum.py`), but no hardware adapter exists.
- The noise model is declared and fixed (`READOUT_ERROR = 0.02`, per-gate error
  rates registered explicitly). It is not calibrated from a device.
- Jobs run inline by default (`run_jobs_inline = True`); Docker Compose sets queue
  mode and starts the RQ worker. `enqueue()` first commits the stable RQ dispatch
  ID, then contacts Redis. If that database write or Redis dispatch fails, the API
  logs the failure and reports delivery as unconfirmed. The approved job and
  decision remain durable, and a researcher can
  retry the *same* still-queued job with
  `POST /api/v1/experiments/{experiment_id}/jobs/{job_id}/retry`. The endpoint
  reuses the immutable persisted `APPROVED` decision; it cannot create a new
  approval or bypass the runner's approval check. The persisted RQ ID plus a Redis
  lock makes concurrent retries reuse an active queue item, including when Redis
  accepted the first dispatch but its acknowledgement was lost. If RQ reports a terminal
  item while the database still says `QUEUED`, the retry fails closed for manual
  reconciliation rather than starting a duplicate run.
- Worker unit tests cover tenant binding order, dispatch arguments, duplicate
  active-job reuse and worker startup. PostgreSQL integration coverage now creates
  a real approved job for one tenant and calls the worker using a non-owner,
  `NOBYPASSRLS` role bound to a different tenant; RLS must hide the job before the
  runner is reached. Queue-mode API and evidence tests use a fake queue and invoke
  its captured callable in-process; they do **not** exercise Redis transport or a
  continuously running consumer. Those database-backed tests require
  `AETHER_TEST_DATABASE_URL`; live Redis delivery and production-load behavior
  remain unverified here.

## 7. The decision engine's quality gate can be unreachable

The hard quality constraint is evaluated on the **lower** bound of the reported
interval. A candidate whose measured ratio is exactly 1.0 therefore passes only
because the interval is clamped at 1.0; against an exact baseline no measured
result can *beat* the baseline, and `compare()` reports that as an integrity
violation rather than a discovery.

**Consequence:** for exact baselines the best possible outcome is `parity`. The
platform cannot demonstrate a quantum advantage on these instances, and does not
claim to.

## 8. Specs must supply their own `quality_estimate`

There is no pilot-run step. A specification without a `quality_estimate` is
decided `INCONCLUSIVE` (`I_NO_PILOT`), which is correct but means a user cannot
get from "new experiment" to "approved" without writing a number by hand.

## 9. Tenancy has known, deliberate gaps

- Login resolves a user by email across tenants. A user may exist in more than
  one tenant; with a single match this is unambiguous, with two it is not.
  Because login runs before a tenant is known, it uses the narrow
  `auth_lookup_user_candidates` `SECURITY DEFINER` function rather than widening
  the `users` policy; the function is revoked from PUBLIC and granted only to
  `aether_app`.
- The JWT secret in the development environment is a placeholder. The test suite
  warns that it is below 32 bytes.
- A password was printed into a chat transcript during development and should be
  rotated.

## 10. What is *not* a limitation

For clarity, these properties are tested and hold (see `tests/test_validation.py`):

- Cross-tenant reads return nothing, for every table with a `tenant_id`.
- A decision that is not `APPROVED` cannot queue a quantum job — enforced in the
  application (`require_approval`), in the database (`ck_jobs_quantum_requires_approval`),
  and in the append-only triggers.
- Finalized evidence cannot be updated or deleted, and cannot be created already
  finalized without a hash chain.
