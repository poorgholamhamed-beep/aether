# Phase 7 held-out evaluation

## Result

The offline contextual bandit cleared its held-out improvement gate on 30 unseen synthetic MaxCut graphs. Its mean reward was **0.304355**, compared with **−0.049841** for the historical-average advisor and **−0.386589** for the seeded-random chooser. The uplift over historical average was **0.354196**, above the configured minimum margin of **0.01**.

The contextual policy beat the historical-average policy on 11 graphs and tied on 19. The baseline did not win on any held-out graph. These are synthetic reward measurements, not evidence of quantum advantage or estimates of real cost, runtime, or quality.

The candidate artifact is marked `inactive`. Its regression suite status is `not_run`, and administrative approval remains required. No model was activated. The experiment decision engine and its approval path were unchanged.

## Dataset and split

The generator requested 120 unique graph instances with 4–8 nodes. It produced four action samples for each graph, for 480 rows. The graph-instance split used 90 training graphs and 30 held-out graphs. The hash sets are disjoint. One duplicate graph draw was resampled during generation.

| Setting | Value |
|---|---|
| Dataset generator seed | `73` |
| Trainer and split seed | `29` |
| Held-out fraction | `0.25` |
| Graph instances / samples | `120` / `480` |
| Training / held-out instances | `90` / `30` |
| Simulator | Qiskit Aer `2.6.3` (`aer_simulator`) |
| Dataset SHA-256 | `sha256:0521b6e2c3006dfc3728440de0724b59e30a573358d5c184ce0ad252a205b4ce` |
| Candidate SHA-256 | `sha256:57482cd9f23326bd9ccbcb5a3e6efb213045f05a3301c26fffbb94164ba37e0c` |

The dataset is synthetic-only. The reward includes synthetic dimensionless resource proxies; the score is not a production metric. The held-out set contains unique canonical graph hashes and does not overlap the training set.

## Aggregate held-out metrics

| Policy | Mean synthetic reward | Wins vs contextual policy |
|---|---:|---:|
| Contextual bandit | `0.304355` | — |
| Historical average | `−0.049841` | 0; 19 ties |
| Seeded random | `−0.386589` | Not pairwise summarized by the trainer |

The contextual bandit's action counts were 3 for depth 1 / 256 shots, 8 for depth 2 / 256 shots, and 19 for depth 2 / 1,024 shots. All actions used the Aer simulator. The single seeded split is a directional offline evaluation, not a statistical significance test or a generalization guarantee.

## Reproduction

Run from `backend/` with the project's development environment:

```sh
python -m app.workers.generate_training_data \
  --instances 120 --seed 73 \
  --output ../artifacts/training-data-120-seed73.json
python -m app.workers.train_advisor \
  --input ../artifacts/training-data-120-seed73.json \
  --output ../artifacts/advisor-candidate-120-graphs.json \
  --seed 29 --test-fraction 0.25
```

The generator now resamples duplicate graph hashes, with a limit of 1,000 attempts per requested instance. This preserves graph-level split independence even when a seeded draw repeats a graph. Generation and training progress are logged without feature vectors or graph text. The repository retains the 625 KB synthetic dataset, inactive candidate artifact, and run log for audit and exact retraining. Repeating both commands reproduced the dataset and candidate hashes exactly.

## Relation to the earlier run

The earlier small evaluation used 12 graphs, 48 action samples, and 3 held-out graphs. It failed the held-out performance gate. The current run expands the dataset tenfold and the holdout tenfold. It does not change any model activation safeguard.


The retained dataset is [`artifacts/training-data-120-seed73.json`](../artifacts/training-data-120-seed73.json). The inactive candidate is [`artifacts/advisor-candidate-120-graphs.json`](../artifacts/advisor-candidate-120-graphs.json). The complete sanitized progress and training log is [`held-out-evaluation.log`](held-out-evaluation.log).

## Predeclared multi-seed regression evaluation

The single-seed result above is historical context only; it is not evidence that the P2 multi-seed criterion passed. The explicit offline runner is `backend/app/workers/evaluate_advisor_matrix.py`. It is not called by application startup, API routes, workers, CI activation logic, or runtime configuration. From `backend/`, invoke it with `python -m app.workers.evaluate_advisor_matrix --output ../artifacts/advisor-matrix`.

Before evaluation, the code declares generator seeds `11, 23, 37, 53, 73`, split seeds `17, 29, 41`, 120 graphs per generated dataset, 25% holdout, the versioned reward policy, feature allow-list/scales/order, action grid, and minimum paired uplift of `0.01` versus historical average. The policy payload is fingerprinted in the report. Each split is graph-level (90 train and 30 holdout hashes); intersections are rejected. Hash overlap across dataset-seed groups is also rejected. Historical-average and seeded-random baselines are evaluated against the same held-out graph outcomes as the contextual policy. The JSON report includes dataset/model hashes, seeds, split hashes, paired outcomes, mean/spread/pass rate, provenance, and graph-size summaries for 4–5, 6–7, and 8-node graphs.

Predeclared matrix gate: at least 80% of the 15 split runs must individually exceed `0.01` uplift over historical average, mean uplift over historical average must exceed `0.01`, and mean uplift over seeded-random must be positive. Per-size-band outcomes are reported for review and do not silently alter the threshold. Passing does not approve or activate a candidate. Regression tests cover policy and seed declaration, feature allow-list rejection, artifact hash/tamper and reproducibility checks in the trainer tests, and inactive/approval-required candidate boundaries.

The full matrix generates 600 graphs, evaluates four actions per graph (2,400 simulator samples), then fits 15 split models. Aer runtime may make this expensive; do not replace the real run with fake-simulator fixtures when making a release decision. No multi-seed result is asserted here. Retain generated outputs for audit.

Rollback: remove the generated `artifacts/advisor-matrix/` directory and revert the standalone evaluator, regression tests, trainer's paired-score reporting, and this documentation. No database migrations, runtime activation settings, model registry, suggestions endpoint, approval logic, or activation path are involved.
