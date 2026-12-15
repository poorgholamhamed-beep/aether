# Aether — Independent Validation Report

Date: 2026-12-14  
Scope: scientific-contract tests and technical tests for the current tree  
New test files:

- `backend/tests/test_scientific_validation.py` — 38 tests, pure (no DB)
- `backend/tests/test_technical_validation.py` — 23 tests (3 pure, 20 database-backed)

> **Closure update (2026-12-14):** All 18 confirmed defects in this report
> (S01–S12, T01–T03) have been fixed. The fixes are in commits `7f6284b`
> (S05–S10), `ab3d4e8` (S03–S04), `4d4ba45` (S01, S11), `fdbb13e`
> (S02, S12), and `d045cd6` (T01–T03). All strict `xfail` markers were removed;
> the full PostgreSQL 16 suite then reported **269 passed, 0 xfailed**. With the
> Phase 3 sandbox and sandbox-runner sidecar tests added afterwards, the suite
> holds 291 tests: 285 pass against PostgreSQL and the six sandbox-container
> tests pass when the Docker image is available. The original findings below
> are retained as the audit record, not as the current status. The S03 test's
> expected interval was updated
> from Wald to Wilson with explicit owner authorization; all other validation-test
> changes were xfail-marker removals only.

## 1. What the project is

Aether is an AI quantum research assistant and hybrid experimentation platform.
Its central rule is that it **does not claim quantum advantage without
measurement**. A MaxCut experiment moves through:

1. **Experiment specification** — graph instance (≤16 nodes), candidate circuit
   parameters, constraints, optional quality/cost/runtime estimates.
2. **Exact classical baseline** — brute-force MaxCut for ≤16 nodes (seeded greedy
   above that).
3. **Pure deterministic decision engine** — structural validation → hard
   constraints (REJECTED) → evidence sufficiency (INCONCLUSIVE) → soft
   constraints → APPROVED. Only `require_approval()` may release a quantum job.
   A database `CHECK` constraint backs the same rule.
4. **QAOA on Qiskit Aer** — measured cut value, hit-rate interval, counts, seed,
   simulator version, provenance tag. Hardware backends are refused, not simulated.
5. **Comparison and evidence** — measured quality ratio vs baseline, verdict
   (`parity`, `classical_better`, `within_baseline_noise`,
   `quantum_better_beyond_noise`, or `integrity_violation` if an exact baseline
   is beaten). The immutable evidence record is canonical-JSON hashed
   (`content_hash`, `manifest_hash`) and chained with `parent_hash`; finalisation
   is one-way and trigger-protected.
6. **Grounded assistant** — BM25 retrieval over a seeded 13-passage Qiskit
   corpus; extractive or model answers where every claim must carry a citation;
   unsupported questions are refused. Tenant isolation is enforced by PostgreSQL
   RLS under a non-owner role (`aether_app`) with `SET LOCAL` tenant context.

### Structure tree (tracked source)

```
aether/
├── DECISION_AND_EVIDENCE.md        normative decision/evidence contract
├── README.md, docs/
│   ├── LIMITATIONS.md, validation.md, docker.md, local-postgres.md
├── docker-compose.yml, infra/init/01_app_role.sql
├── demo.py, demo/run_demo.py
├── frontend/index.html             single-file UI
└── backend/
    ├── alembic/versions/0001_initial.py   schema, RLS, triggers
    ├── app/
    │   ├── api/        auth, experiments, evidence, settings, assistant, deps
    │   ├── core/       config, database (tenant session), security (bcrypt/JWT)
    │   ├── models/     SQLAlchemy entities, constraints, indexes
    │   ├── schemas/    Pydantic request/response validation
    │   ├── seed/       Qiskit documentation corpus + loader
    │   └── services/   decision_engine, evidence, baseline, experiments,
    │                   quantum, retrieval, assistant, policies, runner
    ├── app/worker.py   RQ queue path
    └── tests/          existing 208-test suite + 2 new validation modules
```

## 2. Test design

### Scientific validation (`test_scientific_validation.py`)

- **Classical baseline** — compares `exact_maxcut` against an independent
  brute-force reference on random weighted graphs; verifies bipartite optimum,
  edge-order invariance, valid assignment/cut correspondence; checks the greedy
  approximation is a genuine non-trivial cut.
- **QAOA measurement** — recomputes best cut, hit rate and mean ratio from the
  raw counts with an independent cut function; checks the reported 95% interval
  against the binomial normal interval implied by the measured hit rate; checks
  confinement to the exact optimum, reproducibility and provenance tags.
- **Decision contract** — approval requires budget evidence; platform ceilings
  cannot be removed by user constraints; pre-run estimates cannot claim
  `measured` provenance; confidence intervals must be ordered; malformed
  constraints must fail closed; nonsensical candidate dimensions are structurally
  rejected; verdicts distinguish losses from noise; monotonicity of the quality
  gate; deterministic explanations.
- **Evidence integrity** — canonical serialisation against an independent
  SHA-256 reference; tamper detection across manifest metadata and version;
  recursive key-order invariance; unordered-set handling; instance hash
  sensitivity/invariance.
- **Grounded assistant** — every extractive claim is a verbatim substring of its
  cited passage; model citations outside the supported passage range are
  dropped; unsupported questions never invoke the model; BM25 score ordering;
  prompt/system-rule presence.

### Technical validation (`test_technical_validation.py`)

- **Pure security** — expired JWT rejected, `alg=none` rejected, multibyte
  bcrypt >72-byte passwords refused rather than truncated.
- **API/DB integration** — protected endpoints require auth, refresh tokens are
  rejected as access tokens, hard policies cannot be relaxed through the API,
  malformed graph instances rejected (422), negative node indices and malformed
  candidate payloads/qubit-count mismatch rejected, decision contract enforced
  through the real HTTP path, cross-tenant evidence endpoints return 404 while
  owner verification succeeds, assistant message bounds, artifact versioning.

The module rebuilds the schema in its own module-scoped fixture so its result
does not depend on execution order relative to the existing `test_rls` /
`test_validation` fixtures.

## 3. Results

Commands run from `backend/`:

```sh
# Existing suite before adding tests
AETHER_TEST_DATABASE_URL="postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test" \
  ../.venv/Scripts/python.exe -m pytest tests -q
# -> 208 passed

# Full suite including new validation tests, against PostgreSQL 16.16
AETHER_TEST_DATABASE_URL="postgresql+psycopg://postgres:aether_dev_pg@localhost:5433/aether_test" \
  ../.venv/Scripts/python.exe -m pytest tests
# -> 251 passed, 18 xfailed in 42.40s   (269 total)

# Full suite with no database
../.venv/Scripts/python.exe -m pytest tests
# -> 176 passed, 81 skipped, 12 xfailed in 7.52s
```

The 18 xfails are **confirmed defects**, encoded as `xfail(strict=True)` so the
suite stays green while the defect exists and fails loudly (`XPASS(strict)`) as
soon as the implementation is fixed and the marker should be removed.

The existing baseline without a database is actually 147 passed, 61 skipped
(not the 85/41 stated in the README); only the database-backed count (208) still
matches.

## 4. Confirmed defects

### Scientific / contract defects

| ID | Where | Defect | Impact |
|---|---|---|---|
| **S01** | `services/baseline.py::greedy_maxcut` | Neighbour-side comparison is inverted: nodes are placed on the side of the heavier same-side bucket; unprocessed neighbours default to side 0, so every node ends on side 0. On a connected graph the reported cut is **0.0** (e.g. 10-cycle: greedy 0.0 vs exact 10.0; 20-cycle: 0.0). | The >16-node fallback baseline is unusable; every quantum result would appear infinitely better than the approximate baseline (masked only by the 10% noise floor). |
| **S02** | `services/experiments.py::instance_hash` | Edge list order is hashed as-is; canonical rule 7 requires semantically unordered lists to be sorted. Reversing two edges of the same graph changes `instance_hash`, causing a spurious `E_INSTANCE_MISMATCH`. | Same problem submitted with different edge ordering is treated as a different instance. |
| **S03** | `services/quantum.py::run_maxcut_candidate` / `_normal_interval` | `_normal_interval(successes, n)` expects a success **count**, but callers pass `hit_rate` (a 0–1 proportion); it divides by `shots` again. Concrete: depth 2, 512 shots, seed 7 on C5 → hit_rate 0.3164, reported CI **[0.0, 0.00277]** instead of **[0.276, 0.357]**. | Measured uncertainty is understated by ~2 orders of magnitude; downstream `comparison_quality` inherits an almost zero-width interval, defeating uncertainty-aware gating. |
| **S04** | `services/quantum.py::_normal_interval` | Wald interval collapses to `(1.0, 1.0)` at p_hat = 1 (and `(0,0)` at p_hat = 0): zero width from finite shots. | Claims exact certainty from a finite sample; an interval method with boundary-safe behaviour (e.g. Wilson/Jeffreys/Clopper–Pearson, then any approval clamp applied separately) is needed. |
| **S05** | `services/decision_engine.py::_metric_value` | Missing cost/runtime estimate makes a hard budget constraint return `(None, None)` and be silently skipped. A candidate with only a quality estimate is APPROVED and queues a quantum job. | Violates §4.3 (approval requires cost/runtime within budget with pessimistic uncertainty). Confirmed both pure and through API. |
| **S06** | `services/decision_engine.py::_inconclusive_reasons` + `build_evaluation` | `quality_estimate` is accepted from the client with `provenance: "measured"` (or `prior`); `I_UNDERPOWERED` only fires for `ESTIMATED`. Wide CI `[1.0, 1.2]` (value 1.1) is APPROVED. | Client can bypass the statistical precision gate by mislabelling an estimate; violates "nothing is estimated silently" / provenance integrity. |
| **S07** | `services/decision_engine.py::Estimate` | No validation that `ci95[0] <= ci95[1]` (nor that the point estimate lies inside). Inverted CI `(1.01, 0.99)` yields negative half-width (precision gate skipped) and optimistic lower bound 1.01 → APPROVED. | Malformed uncertainty data can buy approval. |
| **S08** | `services/experiments.py::build_evaluation` | If the spec supplies **any** constraint, `PLATFORM_DEFAULT_CONSTRAINTS` are replaced instead of merged. A single soft user constraint removes the platform hard cost/runtime/quality ceilings; $99 cost estimate is APPROVED. | Direct violation of §3 ("platform constraints the user cannot remove; user constraints may only tighten"). Confirmed pure and through API. |
| **S09** | `services/experiments.py::build_evaluation` + `decision_engine._metric_value` | Unparseable constraint (`severity: "HARD"`, `operator: "GE"` — uppercase) is converted into a `kind="policy"` constraint that `_metric_value` always ignores; it can never fail. Even a quality-0.5 candidate is APPROVED. | Intended "fail closed" comment is not implemented; malformed constraints become inert and remove the rule the user intended. |
| **S10** | `services/decision_engine.py::Candidate.structural_failures` | Only upper ceilings are checked: `depth=-1` and `qubits=0` pass structural validation and can be APPROVED. | Invalid circuits can be approved; the runner later fails after the job was queued. |
| **S11** | `services/decision_engine.py::compare` | For an approximate baseline, any `gain < approximation_gap` becomes `within_baseline_noise`, including a 50% loss (measured 0.5 vs baseline). | A clearly worse candidate is labelled noise-level tie rather than `classical_better`. |
| **S12** | `services/evidence.py::verify_record` | `payload["evidence_version"]` is ignored; the record is rebuilt with the hard-coded `EVIDENCE_VERSION`, so changing the version field still verifies. | Tampering with an unhashed/ignored manifest field goes undetected; `evidence_version` is not covered by the verification calculation. |

### Technical defects

| ID | Where | Defect | Impact |
|---|---|---|---|
| **T01** | `schemas.InstanceSpec.edges_valid` | Checks `u >= n` but not `u >= 0`; edge `[-1, 0, 1.0]` is accepted with HTTP 201. Submitting later reaches `exact_maxcut` with a negative bit shift (HTTP 500). | Input validation gap / server error instead of 422. |
| **T02** | `schemas.ExperimentSpec.candidate` | Candidate is an unvalidated `dict[str, Any]`; `qubits="three"`, `depth="deep"`, `shots="many"` are accepted at creation and raise `ValueError` in `build_evaluation` during submit (HTTP 500). | Validation gap / 500 on malformed client input. |
| **T03** | `schemas.ExperimentSpec` / candidate validation | No link between `candidate["qubits"]` and `problem["n_nodes"]`; a 5-node MaxCut instance with a 3-qubit candidate is accepted and can be approved. | Violates structural requirement that the circuit matches the instance. |

## 5. What passed (selection)

Among the 43 newly passing tests: exact MaxCut equals independent brute force on
random weighted graphs and saturates bipartite graphs; QAOA counts/cut/hit-rate/
mean-ratio aggregation is self-consistent and never exceeds the exact optimum;
measured runs reproduce with the same seed and are provenance-tagged; canonical
digest matches an independent SHA-256 reference and detects tampering of all
hashed manifest metadata; nested key order is hash-invariant; extractive answers
are verbatim quotes of cited passages; unsupported questions never call the LLM;
expired and unsigned tokens are refused; protected routes require auth; hard
policies cannot be relaxed via API; malformed graphs (zero/negative weights,
self-loops, out-of-range nodes, too few nodes) return 422; cross-tenant evidence
and verification endpoints return 404; assistant input bounds and artifact
versioning behave correctly.

## 6. Recommended fix order

1. **S08, S05, S06, S09, S07, S10** — decision-engine integrity. These let a
   candidate be approved without valid evidence or outside platform limits.
2. **S03, S04** — measurement statistics; fix the `successes` argument and use a
   boundary-safe interval.
3. **S01, S02, S11** — baseline/verdict scientific correctness.
4. **S12** — evidence version verification.
5. **T01–T03** — schema hardening at the API boundary.

After each fix, the corresponding strict-xfail test will report `XPASS(strict)`;
remove its `xfail` marker and keep the assertion as a regression test.
