# Aether — Decision Engine and Evidence Model

The two modules everything else in `PROJECT.md` is built against. They answer the
questions the spec left open: *what makes a decision REJECTED vs INCONCLUSIVE*,
*how is quality estimated before a run without claiming unmeasured advantage*, and
*what exactly is hashed so two runs of one experiment agree*.

## What is here

| Path | What it is |
|---|---|
| `DECISION_AND_EVIDENCE.md` | The normative design: constraint schema, reason codes, outcome rules, pilot-based quality estimation, canonical hashing, evidence manifest |
| `backend/app/services/decision_engine.py` | Pure decision engine: constraints → REJECTED / INCONCLUSIVE / APPROVED, post-run comparison, queue guard |
| `backend/app/services/evidence.py` | Canonical JSON, SHA-256 digests, hash chain, record validation and verification |
| `backend/tests/` | 62 tests, no database, no network, no simulator |
| `demo.py` | End-to-end run showing a decision and a finalized evidence record |

## Run it

```sh
python -m venv .venv
.venv/Scripts/python.exe -m pip install pytest
cd backend && ../.venv/Scripts/python.exe -m pytest tests -q   # 62 passed
cd .. && .venv/Scripts/python.exe demo.py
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

- **REJECTED** — at least one hard constraint fails. Every failure is reported, not
  just the first. `may_queue_quantum_job` is always `False`, and
  `require_approval()` is the only gate the orchestrator may pass through.
- **INCONCLUSIVE** — no hard failure, but the evidence cannot justify spending:
  no pilot, a pilot CI that straddles the threshold, an underpowered pilot, two or
  more soft misses, or a predicted gain inside the baseline's own approximation gap.
- **APPROVED** — hard gates pass, the *lower bound* of the quality interval clears
  the threshold, and cost/runtime hold at the pessimistic estimate.

Every number carries a `provenance` tag (`estimated` / `measured` / `prior`). An
exact baseline on ≤16 vertices cannot be beaten; if the data says otherwise the
comparison returns `integrity_violation`, never a result.

## Deliberately left open

Cost-model constants (calibrated in Phase 3), the exact "underpowered" precision
target (provisional ±2%), and whether priors cross tenants (default: no). None of
these change the contract above.
