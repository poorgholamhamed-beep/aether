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
  --output ../artifacts/phase7-training-120-seed73.json
python -m app.workers.train_advisor \
  --input ../artifacts/phase7-training-120-seed73.json \
  --output ../artifacts/phase7-advisor-candidate-120-graphs.json \
  --seed 29 --test-fraction 0.25
```

The generator now resamples duplicate graph hashes, with a limit of 1,000 attempts per requested instance. This preserves graph-level split independence even when a seeded draw repeats a graph. Generation and training progress are logged without feature vectors or graph text. The repository retains the 625 KB synthetic dataset, inactive candidate artifact, and run log for audit and exact retraining. Repeating both commands reproduced the dataset and candidate hashes exactly.

## Relation to the earlier run

The earlier small evaluation used 12 graphs, 48 action samples, and 3 held-out graphs. It failed the held-out performance gate. The current run expands the dataset tenfold and the holdout tenfold. It does not change any model activation safeguard.


The retained dataset is [`artifacts/phase7-training-120-seed73.json`](../artifacts/phase7-training-120-seed73.json). The inactive candidate is [`artifacts/phase7-advisor-candidate-120-graphs.json`](../artifacts/phase7-advisor-candidate-120-graphs.json). The complete sanitized progress and training log is [`phase7-heldout-evaluation.log`](phase7-heldout-evaluation.log).
