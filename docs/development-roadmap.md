# Aether development roadmap

**Status date:** 16 December 2026

**Recommendation:** Verify monitored execution against PostgreSQL and Redis, then test advisor performance across independent synthetic datasets and splits. Keep the advisor inactive until those gates and candidate review are complete.

## Executive direction

Aether has the core experiment path, evidence safeguards, live QAOA monitoring, and an offline advisor prototype. The next development cycle should reduce execution and evaluation uncertainty before adding production-facing model behavior.

The highest-priority gap is infrastructure-backed verification of the monitoring milestone. The suite currently reports 251 passed and 97 skipped tests. Database and container-backed checks were not all run in this environment. The advisor has cleared its performance gate on one synthetic held-out split, but that is not enough evidence for release.

The recommended sequence is: verify monitoring, broaden advisor evaluation, complete candidate governance and regression checks, run in shadow mode, then consider an opt-in advisory pilot. Broader scientific benchmarks and production readiness follow those steps. No milestone in this plan grants the advisor authority to approve experiments or bypass evidence requirements.

## Current project baseline

- **Decision and evidence safeguards:** The deterministic decision engine remains the only authority for experiment approval. The advisor does not create evidence or queue quantum jobs.
- **Live monitoring:** Run-scoped events are stored durably in PostgreSQL and fanned out through the existing Redis Pub/Sub service. The implementation includes authenticated tickets, history replay, reconnect recovery, retry-aware evaluation reservations, and bounded frontend history.
- **Advisor evaluation:** One seeded evaluation used 120 unique synthetic MaxCut graphs, 480 action samples, 90 training graphs, and 30 held-out graphs. Contextual mean reward was 0.304355, compared with −0.049841 for historical average and −0.386589 for seeded random. The candidate remains inactive. See the [held-out evaluation record](held-out-evaluation.md).
- **Validation:** Backend tests report 251 passed and 97 skipped. The frontend monitor suite reports 7 passed. PostgreSQL/Redis integration was unavailable for the latest run.

## Ordered milestones and exit gates

| Order | Milestone | Why it comes next | Exit gate |
|---|---|---|---|
| 1 | Verify monitored execution with real services | The monitor is implemented, but its durable event and tenancy paths need database-backed proof. | Relevant PostgreSQL, Redis, RLS, replay, retry, duplicate-worker, and finalization tests pass in the supported Compose setup. |
| 2 | Establish advisor performance across seeds | The current result comes from one synthetic split and may depend on that split. | A predeclared multi-seed evaluation reports paired uplift, variability, and pass rate against both baselines, with graph hashes disjoint by split. |
| 3 | Complete candidate regression and governance | A passing performance gate alone does not authorize release. | Regression checks pass; each candidate has reproducible provenance, a recorded review decision, and a rollback path. The decision engine remains unchanged. |
| 4 | Run advisor in shadow mode | Shadow operation checks runtime behavior without affecting experiment decisions. | Suggestions are logged separately from scientific evidence, can be disabled, and have no effect on approvals, budgets, or submitted configurations. |
| 5 | Consider a limited advisory pilot | User-visible recommendations should follow successful offline and shadow checks. | Selected users can opt in, ignore or accept suggestions, and still proceed only through existing approval and evidence gates. |
| 6 | Broaden scientific evaluation | Current evidence is limited to small synthetic MaxCut graphs on Aer. | Benchmarks cover larger instances or additional problem classes with appropriate classical comparisons; simulator and hardware results are clearly separated. |
| 7 | Prepare for broader deployment | Wider use needs operational controls and recovery procedures. | Quotas, retention, backup/restore, monitoring, deployment, and rollback procedures are documented and exercised. |

## Milestone 1: verify monitored execution

Run the existing Compose environment with PostgreSQL and Redis. Apply migration `0004_optimizer_run_events` before starting the updated backend. Use the application role so row-level security is active; database-owner runs do not validate tenant isolation.

Prioritize tests for tenant-scoped history access, stream-ticket authorization, durable sequence ordering, WebSocket replay after a gap, reconnect from the last sequence, duplicate worker attempts, and evaluation reservations across retries. Exercise a failure after simulation and confirm partial evidence is rolled back while the job and experiment reach a consistent failed state. Confirm Redis fan-out failure does not remove an already-committed event.

**Completion evidence:** Record the exact test command and database migration head. Add a short Compose smoke-test procedure covering a successful run, a reconnect, and a failed run. Do not add another broker or tracking service for this milestone.

## Milestone 2: repeat the advisor evaluation

Freeze the reward definition, action grid, features, and minimum improvement margin before running the new evaluation. Use several independent generator seeds and several trainer split seeds. A practical first matrix is five dataset seeds crossed with three split seeds, using 120 graphs and a 25% holdout per run. Keep each graph hash wholly in either training or holdout.

For every run, compare the contextual advisor, historical-average advisor, and seeded-random baseline on the same held-out graphs. Report mean reward differences, spread across runs, gate pass rate, and results by graph-size band. Retain dataset and candidate hashes. Keep synthetic reward separate from quality, cost, and runtime evidence.

**Decision gate:** Agree on the acceptance rule before inspecting results. If performance is inconsistent or concentrated in one graph-size band, keep the candidate inactive and investigate the reward model or feature set. Do not adjust the gate after seeing the holdout results.

## Milestone 3: candidate governance

Add a small candidate lifecycle before any production use. A candidate record should link the model artifact to its training data hash, source code version, feature and reward-policy versions, split seeds, aggregate evaluation, regression status, reviewer, approval state, and rollback target.

Regression coverage should verify deterministic suggestions for fixed inputs and seeds, feature allow-list enforcement, malformed artifact rejection, inactive-by-default behavior, and the fact that the advisor cannot call or alter the approval path. A performance-gate pass should remain one input to review, not an activation mechanism.

## Milestones 4 and 5: shadow operation and advisory pilot

In shadow mode, compute suggestions beside normal experiment preparation. Do not display them as instructions and do not change submitted settings. Store suggestions and outcomes through an audited path that is distinct from scientific measurements and optimizer progress events. Provide an operator kill switch and a way to inspect the candidate version used for each suggestion.

Move to an opt-in pilot only after the multi-seed evaluation, regression review, and shadow checks pass. Keep recommendation acceptance explicit. Existing baseline, decision, approval, budget, and evidence requirements continue to apply. Do not enable automatic job approval or unattended quantum execution.

## Milestones 6 and 7: science and operations

Extend scientific evaluation only when suitable baselines are available. The current exact MaxCut solver is bounded to small instances, so larger graphs need a documented classical comparison rather than a direct extrapolation from small simulations. If hardware becomes available, maintain separate result labels and evidence for Aer simulation and hardware runs.

Before broad deployment, test service quotas and failure behavior under expected load. Define retention for optimizer events and candidate records. Exercise backup and restore with tenant isolation intact. Document migration rollback limits, alerting, release checks, and the procedure for disabling the advisor without disrupting ordinary experiment decisions.

## Decisions to keep explicit

- **Activation:** No activation is authorized by this roadmap. The current candidate remains inactive.
- **Approval authority:** The decision engine stays the only experiment approval authority.
- **Infrastructure:** Prefer the existing PostgreSQL, Redis, and Compose stack. Propose any new service only with a demonstrated requirement and an explicit deployment review.
- **Scientific claims:** Synthetic simulation reward is not evidence of quantum advantage, measured quality, cost, or runtime.
