# Limitations

This document is part of Phase 6. It exists because a system that reports what it
cannot do is more useful than one that quietly guesses.

Everything below was verified against the code in this repository, not written
from the specification.

---

## 1. There is no sandbox, so generated code cannot be executed

`PROJECT.md` §13 requires generated code to run in a disposable container with no
network and dropped capabilities. **That container does not exist in this
build.**

- The `CodeArtifact` model records code with a `validation_status` that is always
  `unvalidated`. Nothing in the platform sets a stronger value.
- The assistant may quote code from documentation, and a saved artifact may hold
  code a user pasted, but no path executes it.
- Docker Desktop is not installed on the development machine, and the machine
  already uses Hyper-V, so Docker Desktop would probably not run Linux containers
  even if installed.

**Consequence:** the assistant never presents generated code as tested, and the
product makes no claim that it works. This is honest, but it means Phase 3 is
incomplete and the MVP completion criterion 4 ("validate and execute the circuit
on the Aer simulator under resource limits") is met only for *platform-built*
circuits, not for user code.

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

## 4. `audit_log` has no row-level security policy

`audit_log` carries a `tenant_id`, but no RLS policy is defined on it.

- Rows are written by the service layer (`app/api/auth.py` writes login events).
- No endpoint returns audit rows to a tenant in this build.
- The table is append-only by trigger (`audit_log_append_only`), so a tenant
  cannot alter or erase another tenant's trail.

**Consequence:** enabling RLS without a read policy would hide the rows from the
writer as well, so it was left off deliberately. **A read policy is owed before
any endpoint exposes audit rows**, and the validation suite names this table
explicitly (`NO_TENANT_READ_POLICY`) rather than skipping it silently.

## 5. The database is a local development instance, not a deployment

- PostgreSQL 16 runs on `localhost:5433` with a development password.
- `docker-compose.yml` has never been run end to end (see §1).
- The migration has been verified against a fresh database, but not against a
  production-grade one.
- No backup, no connection pooling under load, no TLS.

## 6. Quantum execution is a simulator, and only one backend

- Only Qiskit Aer is implemented. A hardware backend name is **refused**, never
  silently simulated (`app/services/quantum.py`), but no hardware adapter exists.
- The noise model is declared and fixed (`READOUT_ERROR = 0.02`, per-gate error
  rates registered explicitly). It is not calibrated from a device.
- Jobs run inline by default (`run_jobs_inline = True`). The Redis/RQ path exists
  in `app/worker.py` but has not been run under load, and Redis is not installed
  on the development machine.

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
