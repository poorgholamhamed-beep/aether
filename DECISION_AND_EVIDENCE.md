# Aether — Decision Engine and Evidence Model

**Design Note — companion to `PROJECT.md`**

Version: 1.0  
Status: Design accepted, Phase 4/5 contract  
Scope: Fills the two gaps left open by `PROJECT.md` §4, §7, §8 and §11 — the exact rules of the decision engine, and the exact canonical form of an evidence record.

---

## 0. Why this document exists

`PROJECT.md` specifies that the decision engine is "deterministic hard-constraint checks followed by ranking of eligible candidates", and that evidence records are "hashed, versioned and immutable". Both are correct in intent but leave three questions unanswered that cannot be answered later without rewriting the layers built on top of them:

1. What are the constraints, and what makes an outcome **REJECTED** rather than **INCONCLUSIVE**?
2. How is the expected quality of a quantum candidate estimated *before* it runs, given that "Aether does not claim quantum advantage without measurement"?
3. What exactly is hashed, in what byte order, so that two independent runs of the same experiment produce the same digest?

This note answers all three and defines the contract the rest of the system is built against.

Two rules govern everything below:

- **The decision engine is a pure function.** No database, no network, no clock, no randomness, no I/O. It takes an immutable input record and returns an immutable output record. This is what makes "the decision engine cannot be bypassed" (§15) checkable rather than aspirational.
- **Nothing is estimated silently.** Every number that is not measured carries an explicit provenance tag. An estimate that reaches a user without a tag is a bug.

---

## 1. Vocabulary

| Term | Meaning |
|---|---|
| **Baseline** | The classical result for the same problem instance, produced by a named, seeded algorithm. |
| **Candidate** | A proposed quantum approach, consisting of a circuit specification and a configuration (shots, optimizer, depth). |
| **Constraint** | A named, typed limit with a hard or soft severity. |
| **Reason code** | A stable, machine-readable identifier explaining one part of a decision. |
| **Outcome** | `APPROVED`, `REJECTED`, or `INCONCLUSIVE`. |
| **Pilot** | A short, low-shot quantum run used only to estimate candidate quality before the full run. |
| **Evidence record** | The immutable, hashed manifest of everything an experiment produced. |

---

## 2. The problem instance

The MVP problem class is MaxCut on graphs of at most 16 vertices (§4). The instance is defined once and shared by baseline and candidate, so the comparison is like-for-like:

```json
{
  "problem_class": "maxcut",
  "instance": {
    "n_nodes": 12,
    "edges": [[0, 1, 1.0], [1, 2, 1.0], [2, 0, 1.0]],
    "weights_normalized": true
  },
  "instance_hash": "sha256:…"
}
```

`instance_hash` is computed over the canonical form (§7) of the `instance` object. A candidate whose `instance_hash` differs from the baseline's is rejected outright — this is the single cheapest guard against comparing two different problems.

---

## 3. Constraint schema

A constraint is a typed predicate with a severity. The user supplies constraints in the experiment specification; **the platform also supplies platform constraints that the user cannot remove** (hard limits from §13 and §15, e.g. maximum shots, maximum runtime, permitted backend). User constraints may only tighten, never loosen, platform constraints.

```json
{
  "constraints": [
    {
      "code": "MAX_ESTIMATED_COST_USD",
      "kind": "budget",
      "severity": "hard",
      "limit": 0.05,
      "operator": "<="
    },
    {
      "code": "MAX_RUNTIME_SECONDS",
      "kind": "budget",
      "severity": "hard",
      "limit": 120,
      "operator": "<="
    },
    {
      "code": "MIN_QUALITY_VS_BASELINE",
      "kind": "quality",
      "severity": "hard",
      "limit": 0.98,
      "operator": ">="
    },
    {
      "code": "MIN_BREAK_EVEN_SHOTS",
      "kind": "evidence",
      "severity": "soft",
      "limit": 1.0,
      "operator": ">="
    }
  ]
}
```

### 3.1 Constraint kinds

| Kind | Evaluated against | Notes |
|---|---|---|
| `budget` | Estimated or measured cost and runtime | Deterministic given the cost model |
| `quality` | Estimated or measured quality ratio vs. baseline | See §5 for the estimate, §6 for the measurement |
| `evidence` | Whether a pilot was run and how informative it was | Drives INCONCLUSIVE (§4.2) |
| `eligibility` | Backend capability, circuit depth, qubit count | Purely structural |
| `policy` | Platform-level rules (no hardware, allowed frameworks) | Not user-editable |

### 3.2 Severity

- **hard** — a violation ends evaluation. Outcome is `REJECTED`. No quantum run is queued. This is the only thing that can produce REJECTED.
- **soft** — a violation is recorded and lowers confidence, but does not by itself block. Soft violations are what push an otherwise-passing candidate to `INCONCLUSIVE` when combined with thin evidence.

Severity is a property of the constraint definition, not of the instance, so a user cannot promote a soft constraint to hard at runtime and thereby skip the INCONCLUSIVE path.

---

## 4. Outcomes

The three outcomes are defined by an ordered evaluation. The order matters and is part of the contract.

### 4.1 REJECTED

`REJECTED` is returned if and only if at least one **hard** constraint fails. It is terminal: no quantum job is created. Reason codes list every failed hard constraint, not just the first, so the user sees the whole picture in one pass.

A candidate that is structurally invalid (circuit does not match the instance, qubit count exceeds the limit, depth exceeds the platform ceiling) is rejected at validation, before the engine runs at all. The engine assumes a well-formed candidate.

### 4.2 INCONCLUSIVE

`INCONCLUSIVE` is the outcome the spec needs but never defines. It is returned when **no hard constraint fails, but the evidence is not strong enough to justify a full quantum run.** Concretely, any one of:

- **No pilot was run** and no measured prior exists for this candidate on this instance class.
- **The pilot's confidence interval straddles the quality threshold.** If the pilot estimates quality at 0.99× baseline with a 95% interval of [0.94, 1.04], the estimate cannot distinguish "at baseline" from "worse than baseline". Running the full experiment would spend budget to resolve a question the pilot already showed is unresolved.
- **The pilot was statistically underpowered** — too few shots for the observed variance to meet the precision target.
- **Two or more soft constraints fail** simultaneously. One soft miss is a tradeoff; several together mean the candidate is not understood well enough to spend on.
- **The expected benefit is within the noise floor** of the baseline's own approximation gap. If the baseline is an approximation with a known 1% gap, a predicted 0.5% improvement is not a signal.

`INCONCLUSIVE` is not a failure state. It is a documented, evidence-backed decision that more information is needed, and the evidence record says exactly which condition triggered it and what would resolve it. The spec's §2 calls a "justified rejection of quantum execution" a success; INCONCLUSIVE is the sibling of that: a justified deferral.

### 4.3 APPROVED

`APPROVED` requires all of:

- no hard constraint fails;
- the pilot (or a recorded prior) yields a quality estimate whose **lower bound** of the 95% interval meets the quality threshold — note *lower bound*, not point estimate;
- estimated cost and runtime are within budget with the estimate's own uncertainty applied pessimistically;
- the candidate is eligible on the target simulator.

Only then is a quantum job queued.

### 4.4 Order of evaluation (normative)

```
validate candidate (structural)  ──fail──▶ invalid (never reaches engine)
        │
        ▼
hard constraint check  ──fail──▶ REJECTED   (terminal, no job)
        │ pass
        ▼
evidence sufficiency  ──insufficient──▶ INCONCLUSIVE (no full run; pilot may be re-queued)
        │ sufficient
        ▼
soft constraint check  ──≥2 fail──▶ INCONCLUSIVE
        │ <2 fail
        ▼
APPROVED ──▶ queue quantum job
```

---

## 5. Estimating candidate quality before the run

This is the delicate part. The spec forbids claiming advantage without measurement, so the pre-run estimate must be (a) cheap, (b) honest, and (c) clearly separated from the post-run measurement.

**Method: a seeded pilot run, not a learned model.**

The pilot executes the candidate at low shots (default: 256, capped at 1024) with a fixed seed. From the pilot:

- `pilot_quality_ratio` = best observed cut value / baseline cut value, point estimate.
- A confidence interval is derived from the shot-level variance of the observed cut distribution (bootstrap over shots, fixed seed, 2000 resamples). For QAOA at low depth on small MaxCut, the empirical distribution over shots is the honest uncertainty — a parametric assumption would be a fabrication.

The estimate is tagged:

```json
{
  "quality_estimate": {
    "value": 0.994,
    "ci95": [0.961, 1.012],
    "method": "pilot_bootstrap",
    "shots": 256,
    "seed": 12345,
    "provenance": "estimated",
    "measured": false
  }
}
```

`provenance` is one of `estimated` (pilot), `measured` (full run), or `prior` (historical average from this tenant's own finished experiments on the same instance class — the "simple historical averages" allowed by §4). Nothing else. A learned model is explicitly deferred (§4) and must not appear here until it can be validated.

**Cost and runtime** are estimated from a static model calibrated on the simulator: transpiled depth × shots, plus optimizer iterations, multiplied by the platform's per-shot cost rate. The estimate is pessimistic — the upper bound of the model's error is used for budget checks, so a candidate cannot pass a budget test on an optimistic rounding.

### 5.1 The noise floor

Before comparing, the engine subtracts the baseline's own approximation gap. `BaselineResult` carries `quality_bound`: for an exact baseline (NetworkX `maxcut_*` on ≤16 nodes, which is feasible) the gap is zero and the bound is the true optimum. For an approximate baseline the gap is recorded. Any quantum improvement smaller than the gap is not evidence of anything and must not be presented as such.

---

## 6. Measured outcomes and comparison

After an approved run, the comparison record holds both sides with their provenance and a `verdict` field that is computed, never asserted:

| Baseline | Quantum | Verdict |
|---|---|---|
| exact, optimal | equal | `parity` |
| exact, optimal | better | **impossible** — flag as a bug, do not report |
| exact, optimal | worse | `classical_better` |
| approximate, gap g | better by < g | `within_baseline_noise` |
| approximate, gap g | better by ≥ g | `quantum_better_beyond_noise` |

The second row is the important one: with an exact baseline on ≤16 vertices, quantum cannot beat it. If the data says it did, the pipeline is wrong — the evidence service records the discrepancy as an integrity violation rather than a result. This is the cheapest possible defense against the exact failure mode the spec is built to prevent.

---

## 7. Canonical serialization and hashing

Two runs of the same experiment must produce the same hash on the same inputs. That requires a single canonical form.

**Rules (normative):**

1. JSON, UTF-8, no BOM.
2. Object keys sorted lexicographically by Unicode code point, recursively.
3. No insignificant whitespace: separators are `,` and `:` with no spaces.
4. Numbers: integers as integers; floats serialized with `repr()`-shortest round-trip form (Python `json.dumps` default). NaN and Infinity are forbidden — they raise rather than serialize.
5. Strings: NFC-normalized before hashing.
6. `null` is distinct from absent. An absent key is absent; it is never materialized as `null` for hashing purposes.
7. Any list whose order is not semantically meaningful must be sorted by its canonical element form before hashing. Timestamps are always included as explicit fields, never implied.

**Digest:** `sha256:` + lowercase hex of `SHA-256(canonical_bytes)`.

**Chain:** each evidence record contains `parent_hash` — the digest of the immediately preceding record for the same experiment (or the string `"genesis"` for the first). Tampering with any record breaks every subsequent hash. The chain is per-experiment, so a tenant can verify one experiment without replaying the whole database.

---

## 8. The evidence record

```json
{
  "evidence_version": "1.0",
  "experiment_id": "…",
  "tenant_id": "…",
  "created_at": "2026-12-12T00:00:00Z",
  "parent_hash": "sha256:…",
  "policy_version": "1.0",
  "sections": {
    "specification": { … },
    "instance": { … },
    "baseline": { … },
    "candidate": { … },
    "decision": { … },
    "quantum_run": { … },
    "comparison": { … },
    "environment": { … }
  },
  "content_hash": "sha256:…",
  "manifest_hash": "sha256:…"
}
```

- `content_hash` — digest over `sections` only. This is the scientific content.
- `manifest_hash` — digest over the whole record *excluding* `manifest_hash` itself, including `content_hash` and `parent_hash`. This is the chain link.
- `environment` records framework versions (Qiskit, Aer, Python), simulator name and noise model, platform version, and the git commit — everything needed to reproduce the run. Omitting it makes the record non-reproducible and is treated as a validation failure.

**Immutability** is enforced at three levels: the application never issues an UPDATE on a finalized record; the table has no UPDATE grant for the application role; and a database trigger rejects any UPDATE or DELETE on finalized rows. Finalization is a one-way transition, `DRAFT → FINALIZED`, guarded by the trigger.

---

## 9. Reason codes

Stable identifiers, never renumbered, never reused. Grouped by prefix.

| Code | Meaning | Outcome |
|---|---|---|
| `E_INSTANCE_MISMATCH` | Candidate and baseline ran on different instances | REJECTED |
| `E_BUDGET_COST` | Estimated cost exceeds hard budget | REJECTED |
| `E_BUDGET_RUNTIME` | Estimated runtime exceeds hard budget | REJECTED |
| `E_QUALITY_BELOW_THRESHOLD` | Lower CI bound below hard quality threshold | REJECTED |
| `E_BACKEND_INELIGIBLE` | Candidate not runnable on the target simulator | REJECTED |
| `E_DEPTH_EXCEEDED` | Circuit depth over platform ceiling | REJECTED |
| `E_QUBITS_EXCEEDED` | Qubit count over platform ceiling | REJECTED |
| `E_POLICY_VIOLATION` | Violates a platform policy constraint | REJECTED |
| `I_NO_PILOT` | No pilot and no recorded prior | INCONCLUSIVE |
| `I_CI_STRADDLES_THRESHOLD` | Quality CI includes the threshold | INCONCLUSIVE |
| `I_UNDERPOWERED` | Pilot too small for required precision | INCONCLUSIVE |
| `I_MULTIPLE_SOFT_MISSES` | ≥2 soft constraints failed | INCONCLUSIVE |
| `I_WITHIN_NOISE_FLOOR` | Predicted gain below baseline gap | INCONCLUSIVE |
| `I_INCONCLUSIVE_CI` | Post-run measurement CI straddles threshold | INCONCLUSIVE |
| `W_SOFT_COST` | Soft budget constraint missed | (does not decide) |
| `W_SOFT_RUNTIME` | Soft runtime constraint missed | (does not decide) |
| `A_ALL_HARD_PASS` | Every hard constraint passed | APPROVED |
| `A_QUALITY_CI_ABOVE` | Lower CI bound above threshold | APPROVED |
| `A_WITHIN_BUDGET_PESSIMISTIC` | Budget holds even at pessimistic estimate | APPROVED |
| `X_INTEGRITY_BASELINE_EXACT_BEATEN` | Measured result beat an exact baseline — pipeline bug | integrity flag |

Each code carries a human-readable explanation template filled from the numbers, so the UI never has to invent wording and two users seeing the same decision see the same sentence.

---

## 10. Policy versioning

`policy_version` is a monotonic string on every decision and every evidence record. Changing a threshold, a reason code's meaning, the pilot size, or the noise-floor rule bumps it. The regression suite (§12 of `PROJECT.md`) runs before any bump, and every evidence record states which policy produced it — so a 2026 decision remains interpretable in 2028 without guessing what the rules were.

Constraints, reason codes and outcome rules are data plus pure code. They are never read from an environment variable at runtime and never edited by the assistant.

---

## 11. Test surface this creates

The design above is deliberately shaped so the important properties are testable without a database, a network, or a simulator:

1. **Determinism** — same input, same output, 1000 times, including key order and float formatting.
2. **Terminality of REJECTED** — no code path from a REJECTED decision to a queued job.
3. **No bypass** — the orchestrator cannot construct a quantum job without a decision object bearing `APPROVED`.
4. **INCONCLUSIVE correctness** — each of the five triggers fires in isolation and in combination.
5. **Hash stability** — reordering input keys does not change the digest; changing one value does.
6. **Chain integrity** — mutating record *n* invalidates records *n+1…*.
7. **Exact-baseline guard** — a measured improvement over an exact baseline raises the integrity flag and is never reported as a result.
8. **Pessimism** — a candidate within the estimate's error band but outside budget is rejected.
9. **Provenance** — no number leaves the engine without a `provenance` tag.

---

## 12. What this note does not decide

Left open deliberately, to be settled when the corresponding phase is built:

- The exact cost model constants (calibrated against the Aer adapter in Phase 3).
- The precision target that defines "underpowered" (provisional: ±2% at 95%).
- Whether historical priors from one tenant may inform another's INCONCLUSIVE decision (default: no — tenant isolation applies to priors too).
- The evidence export package format for publications (§5 of `PROJECT.md`).

None of these change the contract above; they fill in constants.
