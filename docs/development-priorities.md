# Aether development priorities

**Status date:** 16 December 2026
**Purpose:** Suggested development workflow for future planning. Priorities are recommendations based on the reviewed repository, not a commitment to implement every item in this order. Revisit them as deployment needs and test evidence change.

## Current state

Aether has an experiment lifecycle, a deterministic decision gate, evidence manifests, a sandbox, an offline advisor, and live QAOA monitoring. The monitor uses PostgreSQL for durable events and Redis Pub/Sub for live fan-out.

The latest backend unit-mode run on `feat/p3-vector-retrieval` reported 303 passed and 115 skipped tests (418 collected). The skips include PostgreSQL-dependent tests and six Docker-image tests. Docker Compose and PostgreSQL integration have not run for this worktree; the frontend suite reported 10 passed.

The advisor’s latest completed synthetic evaluation used 120 unique MaxCut graphs, 480 action samples, and a 90/30 train/holdout split. Its contextual policy cleared the performance gate on that held-out split. The regression suite passes. A five-dataset-seed by three-split-seed evaluation is implemented but has not been run. The candidate remains inactive, and administrative approval is required. Synthetic reward does not establish measured quality, cost, runtime, or quantum advantage.

## P1 — address before relying on affected paths

**Implementation status on `fix/p1-safety-and-delivery`:** items 1–3 have
implementation and regression tests. Item 3's unit tests passed in the latest run;
items 1–2 and the database-backed Redis-outage test were skipped because
`AETHER_TEST_DATABASE_URL` is unset. For item 4, a public-API Compose smoke script
and a database-backed Pub/Sub-outage regression test have been added, but neither
has been run: Docker is unavailable in the current sandbox. Do not treat items 1,
2, or 4 as verified until their service-backed gates pass.

### 1. Control external disclosure of tenant evidence

A global model key enables provider use for answers built from tenant evidence. Retrieved evidence and the user’s question are included in the provider request. This is a new gap beyond the proposed live-provider smoke test.

**Evidence:** `backend/app/services/retrieval.py:173-200`, `backend/app/api/assistant.py:167-175, 265-268`, and `backend/app/services/assistant.py:224-230`.

**Suggested work:** Default to extractive-only answers for tenant-specific evidence unless the tenant has explicitly authorized an approved provider. Alternatively, enforce a documented and tested redaction or allow-list before forming the provider request.

**Done when:** Tests show that no-consent requests do not call the provider, opted-in requests send only permitted fields, and one tenant’s evidence never enters another tenant’s provider payload. Record the policy decision without logging secrets. Complete this gate before enabling external-model answers over tenant evidence.

### 2. Resolve ambiguous multi-tenant login selection

**Attachment proposal 5 — new issue.** Multiple active accounts can share an email and match the submitted password. Current query order can decide which account receives the token.

**Evidence:** `backend/app/api/auth.py` account-candidate matching and login selection.

**Suggested work:** Require an explicit tenant selector or return a non-disclosing `409 Conflict` without issuing a token.

**Done when:** PostgreSQL/RLS tests cover same-email accounts with matching and different passwords, explicit tenant selection, invalid credentials, inactive users, and tenant claims. The ambiguous case must never issue a token.

### 3. Enforce production JWT-secret policy

**Attachment proposal 7 — new validation.** Secret strength is not currently checked at startup. A long but predictable value is still unsafe.

**Evidence:** `backend/app/core/config.py` and `.env.example`.

**Suggested work:** Require at least 32 bytes and require an explicit high-entropy secret in production. Reject the built-in development default in production. Document generation of a random secret and keep test secrets separate.

**Done when:** Startup rejects short secrets and the known default in production, while valid development and test secrets still support token round trips.

### 4. Verify the existing queued worker and monitor in Compose

**Attachment proposal 1 — wiring already exists; verification and documentation are new.** Compose sets `RUN_JOBS_INLINE=false` and starts `python -m app.worker`. Standalone settings default to inline mode. Inline execution delays the submit response until completion, so the normal UI cannot open a live stream during that request, although events can still be persisted and replayed later. The README also contains a contradictory “No RQ worker running” statement.

**Evidence:** `docker-compose.yml`, `backend/app/worker.py`, and the worker/inline settings; reconcile the relevant README text.

**Suggested work:** Run an approved optimizer-enabled job through Compose. Confirm worker pickup, durable event order, authenticated WebSocket delivery, event replay after reconnect, and terminal status. Test Redis loss and preserve PostgreSQL-committed events. Correct the stale README statement.

**Done when:** A reproducible integration check demonstrates live queued streaming and replay with application-role RLS enabled. Record migration head and test commands.

## P2 — close correctness, safety, and release-readiness gaps

P2 work should follow the P1 safeguards for any affected path. Several items can proceed in parallel once the CI and database test environment are available.

### Database, approval, and evidence integrity

#### Enforce same-tenant parent and child relationships

RLS scopes rows by their tenant field, but separate foreign keys do not ensure that related rows share a tenant. An experiment can reference a user from another tenant; decisions, jobs, and evidence can reference an experiment while carrying a different tenant ID.

**Evidence:** `backend/alembic/versions/0001_initial.py:186-220, 227-256, 261-304, 309-335`; current RLS policies at `:417-426`; `backend/tests/test_rls.py` does not test mismatched parents.

**Suggested work:** Audit tenant-scoped relationships and add composite unique keys and composite foreign keys for experiment-owner, decision/job/evidence-to-experiment, and applicable event relationships. Update ORM metadata, migration, and test-bootstrap schema together.

**Done when:** Privileged-role database tests reject cross-tenant parent/child mismatches on insert and update and allow valid same-tenant rows.

#### Bind runner approval to the specific experiment and tenant

The runner checks that an approval decision exists and is approved, but does not check that it authorizes the job’s experiment and tenant.

**Evidence:** `backend/app/services/runner.py:249-257`; the simple approval foreign key is in `backend/alembic/versions/0001_initial.py:283-300`.

**Suggested work:** Reject a run unless the decision’s `experiment_id` and `tenant_id` match the job. Add composite-FK enforcement where practical.

**Done when:** Tests show mismatched approvals are refused before simulator or evidence work, while a matching approved decision runs. Rejected and inconclusive decisions remain refused.

#### Verify persisted evidence metadata against the manifest

Evidence verification currently checks the manifest but does not compare separately stored database columns for hashes, identity, version, policy, and parent linkage.

**Evidence:** `backend/app/api/evidence.py:94-106`; duplicate fields in `backend/app/models/__init__.py:327-351`; finalization in `backend/app/services/runner.py:185-203`; current manifest-tamper tests in `backend/tests/test_evidence.py:187-210`.

**Suggested work:** Compare duplicated persisted fields with their manifest values before verification and return a record-specific integrity problem for each mismatch.

**Done when:** Database-backed tests alter each duplicated hash, identity, version, policy, or parent field and verification returns `verified=false`; normal records and chains still verify.

### Experiment lifecycle, authentication, and input correctness

#### Make concurrent experiment submission idempotent

Two requests can both observe a draft before either commits, creating duplicate decisions or jobs. The current test covers only sequential resubmission.

**Evidence:** `backend/app/api/experiments.py:148-175, 204-237`; no decision uniqueness at `backend/alembic/versions/0001_initial.py:227-256`; non-unique job index at `:261-304`; sequential test at `backend/tests/test_api.py:185-193`.

**Suggested work:** Serialize submission with a row lock or atomic conditional status claim. Enforce the one-submission invariant in the database and return a stable conflict or existing result to a losing request.

**Done when:** A barrier-based PostgreSQL test submits the same draft concurrently and creates at most one decision and one quantum job.

#### Add single-use refresh-token rotation and revocation

Refresh tokens include a `jti`, but the endpoint does not record or consume it. The same unexpired token can be replayed to obtain more token pairs.

**Evidence:** `backend/app/core/security.py:68-78`; `backend/app/api/auth.py:146-164`; refresh replay/revocation coverage is absent from the inspected models, migrations, and `backend/tests/test_api.py:66-74`.

**Suggested work:** Persist a non-reversible token identifier or family state, consume the presented credential atomically, and support revocation without storing raw bearer tokens.

**Done when:** Replay returns 401; concurrent refreshes of one token yield at most one success; revocation blocks later refreshes.

#### Reject non-finite graph weights

The edge validator rejects nonpositive values but accepts NaN and positive infinity. Those values can flow into baseline or quantum calculations.

**Evidence:** `backend/app/schemas/__init__.py:66-84`; downstream baseline and quantum paths at `backend/app/services/baseline.py:23-62` and `backend/app/services/quantum.py:100-115, 209-240`; existing malformed-edge tests at `backend/tests/test_technical_validation.py:194-220` do not cover finiteness.

**Suggested work:** Require `math.isfinite(w)` before the existing positive-weight check.

**Done when:** Schema/API tests reject NaN and both infinities before experiment creation or execution, while finite positive weights remain valid.

### Sandbox security and resource control

#### Authenticate and isolate the Docker-socket runner

The runner accepts `/run` without caller authentication and uses the Docker socket. Its default Compose network is the main access boundary.

**Evidence:** `backend/app/services/sandbox_runner.py:42-70, 95-100`; Docker socket mount and service network in `docker-compose.yml:47-60`.

**Suggested work:** Authenticate backend-to-runner requests and place the runner on a dedicated network reachable only by the backend. Do not mount the Docker socket into broader application containers.

**Done when:** Missing or invalid credentials are rejected, authorized calls still work, and topology checks show unrelated services cannot reach the runner.

#### Bound subprocess output before buffering

The host process captures complete stdout and stderr before truncating them. The container memory limit does not bound that host-side buffering.

**Evidence:** `backend/app/services/sandbox.py:188-194, 144-153, 81-84`; current tests at `backend/tests/test_sandbox.py:124-145, 240-245` do not flood output.

**Suggested work:** Enforce a combined byte cap while reading, safely terminate or drain the process, and return a truncation indicator without materializing excess output.

**Done when:** Large stdout/stderr floods and concurrent executions stay within a documented memory and response-size cap.

### Build, CI, and readiness gates

#### Make dependency builds reproducible

Backend and sandbox dependencies use open-ended lower bounds, and the sandbox base image uses a floating tag.

**Evidence:** `backend/sandbox/Dockerfile:7,17`; `backend/requirements.txt:1-16`; `backend/requirements-dev.txt:1-4`; `backend/pyproject.toml:7-12`; `backend/Dockerfile:26-27`.

**Suggested work:** Pin the sandbox base image by digest and lock backend and sandbox dependencies with hashes. Use locks in builds and define controlled updates and vulnerability checks.

**Done when:** Rebuilding the same revision resolves the same versions and hashes, and a deliberate lock update runs through the required test and security checks.

#### Add required CI for release-critical tests

The repository documents tests and migration checks but has no automated CI workflow. Service-dependent suites can skip when their dependencies are unavailable.

**Evidence:** No CI configuration found; test commands in `README.md:187-221`; migration testing in `docs/local-postgres.md:40-50`; frontend tests in `frontend/optimizer-monitor.test.js:1-4`; conditional skips in `backend/tests/conftest.py:19-22` and `backend/tests/test_sandbox.py:35-42`.

**Suggested work:** Add required jobs for backend unit tests, frontend tests, PostgreSQL/RLS tests against Alembic migrations, and Docker-backed sandbox tests. Unexpected skips must fail the corresponding integration job.

**Done when:** A deliberate test, migration, or sandbox failure blocks the check, and each integration job reports zero service-related skips.

#### Separate liveness from dependency-aware readiness

The health endpoint returns HTTP success with a degraded body after a failed database check and does not cover dependencies required by queued mode.

**Evidence:** `backend/app/main.py:60-73`; queued services in `docker-compose.yml:68, 75, 89-107`; no backend healthcheck at `docker-compose.yml:62-88`; health tests do not assert failure status.

**Suggested work:** Define liveness separately from mode-aware readiness. Readiness should return non-2xx when a required dependency is unavailable, and Compose should use that endpoint.

**Done when:** Tests cover database failure and queued-mode Redis failure. Inline mode does not require Redis readiness.

### Scientific, advisor, and assistant workflow

#### Improve measurement and define the bounded experiment pilot

**Attachment proposal 2 — new workflow.** The pilot workflow is not implemented. Run-derived quality is treated as measured, and the current submit flow accepts drafts rather than resubmitting completed experiments.

**Suggested work:** Record uncertainty, seed, shots, backend, circuit depth, full parameter vectors, graph hash, and measured outcomes. Keep estimates distinct from measurements. Define pilot creation, estimate persistence, and decision recomputation. Use a suitable classical baseline beyond the range where exact MaxCut is practical. Keep Aer simulation distinct from hardware results.

**Implemented (bounded simulator pilot):** `POST /api/v1/experiments/{id}/pilot` is explicit opt-in, limited to 2–16-node graphs, depth 1–4, and 32–1,024 shots, and only accepts the supported Aer simulator backends. Identical requests for the same graph are idempotent. The tenant-scoped `scientific_pilots` record retains the actual measured output, 95% interval, method, seed, backend/simulator, circuit depth, full angle vectors, and graph hash. It writes a distinct estimate with `provenance=estimated` into the still-draft candidate for the normal submit-time decision evaluation; that does not convert pilot data into full-run evidence or alter the approval gate. The pilot does not queue any job. See `backend/tests/test_api.py` for the contract test.

**Done when:** The pilot is opt-in, bounded, idempotent, and records method, seed, shot count, uncertainty, and estimated provenance. Threshold-straddling estimates remain `INCONCLUSIVE`; a pilot never auto-queues a full run.

#### Evaluate the advisor across independent seeds before exposure

The advisor has one synthetic held-out result. The model remains inactive, and its regression suite has not run.

**Suggested work:** Use multiple generator and trainer seeds. An initial matrix can use five dataset seeds crossed with three split seeds, 120 graphs per set, and a 25% holdout. Keep graph hashes disjoint and freeze the reward, features, action grid, and acceptance rule before evaluation. Report paired uplift against historical-average and seeded-random baselines, spread, pass rate, and graph-size bands. Run regression checks for feature validation, malformed artifacts, reproducibility, inactive-by-default behavior, and approval boundaries.

**Done when:** A predeclared multi-seed rule passes, regression checks pass, source/data/split details and rollback steps are recorded, and a human reviewer approves the candidate. A gate pass never activates a model by itself.

#### Validate the assistant provider only after the P1 data policy

**Attachment proposal 4 — new validation, with existing stubs and fallback.** Citation tests check reference shape and range, not whether the cited passage supports the claim.

**Suggested work:** Add deterministic tests for uncited sentences, malformed/out-of-range references, and fabricated but in-range citations. Preserve extractive fallback. After the P1 data-sharing control passes, run a manually triggered, cost-capped smoke test with non-sensitive fixtures, an environment-only key, and request/spend caps.

**Done when:** Reviewed fixtures return correctly attributed answers; provider failure preserves fallback; secrets are not logged. The smoke test is not a substitute for the tenant data-sharing policy.

#### Run advisor shadow checks before user-facing suggestions

Shadow mode belongs after offline evaluation and governance. Recommendations must not change experiments, evidence, budgets, approvals, or jobs.

**Suggested work:** Keep shadow output separate from scientific measurements and optimizer events. Add provenance and a kill switch.

**Done when:** Tests prove shadow execution cannot mutate experiment or decision state, and an operator can disable it immediately.

### Researcher workflow

#### Show the complete experiment list

The UI requests only the first 100 experiments and ignores the API’s pagination metadata.

**Evidence:** `frontend/index.html:1259-1264`; pagination API at `backend/app/api/experiments.py:105-135` and `backend/app/schemas/__init__.py:178-183`.

**Suggested work:** Add previous/next navigation or safely retrieve all pages, and show the range and total.

**Done when:** A test with more than 100 records can reach older items without duplicates or gaps.

#### Make experiment actions keyboard-operable

Experiment rows respond to pointer clicks but are not focusable or keyboard-activated controls.

**Evidence:** `frontend/index.html:562-567, 1222-1224`; no browser-level interaction tests were found.

**Suggested work:** Use a real link/button or a correctly labelled focusable action with Enter/Space handling and visible focus.

**Done when:** Keyboard and pointer tests pass, and assistive technology can identify the action and selected experiment.

#### Distinguish failed detail requests from genuine absence

The detail page converts failed jobs, decision, evidence, and verification requests into empty arrays or null values.

**Evidence:** `frontend/index.html:1281-1287, 589-651`; a missing decision returns 404 at `backend/app/api/experiments.py:301-316`.

**Suggested work:** Separate valid absence from operational failure, preserve successful sections, and show accessible per-section error and retry states.

**Done when:** Tests prove an outage cannot appear as definitive “no evidence” or “no decision.”

## P3 — defer capability expansion until P1 and P2 gates pass

### Complete retrieval with vector search

**Attachment proposal 6 — optional implementation and offline evaluation.** The seeded corpus has 13 passages. BM25 remains the default; vector schema support is conditional.

**Suggested work:** Add curated ingestion, reproducible embedding generation and backfill, vector queries, lexical fallback, tenant scoping, and citation preservation as one evaluated feature. Do not treat the flag alone as implementation.

**Done when:** A measured comparison shows retrieval improvement without citation, fallback, or tenant-isolation regressions.

**P3 implementation status (16 December 2026):** `feat/p3-vector-retrieval` adds a lazy CPU-only local encoder pinned to `sentence-transformers/all-MiniLM-L6-v2` revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. The optional hashed dependency lock pins `sentence-transformers==6.3.0` and a CPU PyTorch wheel. Vector retrieval is behind `USE_VECTOR_RETRIEVAL=false`; missing vector support, unavailable cache, or an error falls back to BM25. Queries include shared and matching-tenant predicates. Only current embeddings with matching model, revision, and content fingerprint qualify. Reciprocal-rank fusion keeps source/version/ordinal citations. The separate backfill requires an owner/maintenance role and reads shared public documentation only.

**Offline benchmark:** The pinned CPU evaluation embedded 13 seeded public Qiskit passages and 20 fixed labeled queries. BM25 scored MRR@3 `0.716667`, recall@3 `0.80`; vector-only scored MRR@3 `0.85`, recall@3 `1.00`; hybrid scored MRR@3 `0.783333`, recall@3 `0.90`. Hybrid uplift was `0.066666`, above the predeclared `0.05` gate, and hybrid recall did not regress. A second run with Hugging Face offline mode enabled produced a byte-identical report. Corpus/query hashes and query-level rankings are in `artifacts/retrieval-evaluation.json`.

**Remaining release gates:** The benchmark is small and curated. It does not establish performance on tenant content or other corpora. The unit suite reports 303 passed and 115 skipped; six skips need the sandbox image and the others need PostgreSQL. This sandbox has no Docker or PostgreSQL service, so migration upgrade, pgvector query execution, RLS/tenant-isolation integration, and backfill have not run. Compose YAML parsed, but `docker compose config` and an image build were unavailable. Keep vector retrieval off until those service-backed checks and review pass. The advisor remains inactive; the suggestion API and candidate activation keep their existing evaluation, shadow-review, and explicit-approval prerequisites.

### Add the advisor suggestion API after shadow review

**Attachment proposal 3 — new endpoint, with existing feature extraction and advisor classes.** There is no suggestion route or runtime-loaded contextual candidate. The endpoint overlaps with the existing evaluation, governance, and shadow stages.

**Suggested work:** After P2 evaluation and shadow gates pass, expose a tenant-scoped, read-only endpoint for an approved artifact. Return model/method provenance and a reproducible seed. Do not modify experiment settings, evidence, decisions, budgets, or jobs.

**Done when:** The endpoint reports unavailable when no approved artifact or valid baseline exists. Tests prove suggestions cannot mutate the experiment lifecycle.

### Build candidate activation as the last advisor step

**Attachment proposal 8 — new runtime/activation path; governance stages already exist.** There is no runtime registry or activation route. The candidate remains inactive.

**Suggested work:** Add activation only after repeated evaluation, regression, governance, shadow checks, and human review. Use isolated reproducible data; live user data is not required. Preserve an immediate rollback and kill switch.

**Done when:** The approved artifact, source/data hashes, reviewer, and rollback path are recorded. The default remains inactive, and no activation occurs without explicit administrative approval.

## Suggested sequence across priority groups

1. Close P1 tenant-data sharing, ambiguous login, and production JWT gaps. Verify the already-wired queued worker/monitor in the service-backed Compose environment.
2. Establish reproducible CI and dependency locks, then add database relationship constraints and bind approvals and evidence verification to the correct tenant and experiment.
3. Close submission concurrency, refresh-token replay, and non-finite input gaps. Secure the sandbox runner and bound host-side output.
4. Complete readiness, load/recovery checks, measurement provenance, pilot semantics, and multi-seed advisor evaluation.
5. Finish deterministic assistant citation checks, researcher UI pagination/accessibility/error states, and shadow evaluation.
6. Consider vector retrieval, the suggestion API, opt-in advisor use, and activation only when their preceding gates pass.

The decision engine remains the only experiment approval authority. No model activation is authorized by this guide.
