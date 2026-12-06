# holdout run r20261206T205127Z

Mode: mock. Label: holdout-mock. Commit: 645a59ea7bedce9ce3b8499ac92394e76fa72e47. Blind run.

| Check | Result |
|---|---|
| Lost messages | 0 of 139 |
| Messages in more than one place | 0 |
| PII values leaked | 0 of 28 planted (tables, responses and 386 model calls checked) |
| Failure cases captured | 10 / 10 runnable, 0 not run |
| Outbox rows without approval | 0 |
| Approval invariants (sequential and concurrent) | ok |
| Request without the webhook token refused | ok (status 403) |
| Contract violations | 0 |
| Accuracy (not meaningful: mock model) | 87.7% (95% Wilson 80.9%-92.3%, n=130) |
| Macro-F1 (not meaningful: mock model) | 88.2% |
| Latency p50 / p95 (not meaningful: mock model) | 0.1008 / 0.1319 s (n=130) |

Gates failed: none

## Failure cases

| Case | Code | Result | Reason |
|---|---|---|---|
| hold-131 | INVALID_JSON | captured |  |
| hold-132 | MISSING_FIELD | captured |  |
| hold-133 | INVALID_FIELD | captured |  |
| hold-134 | EMPTY_TEXT | captured |  |
| hold-135 | EMPTY_TEXT | captured |  |
| hold-136 | TEXT_TOO_LONG | captured |  |
| hold-137 | MODEL_TIMEOUT | captured |  |
| hold-138 | MODEL_UNAVAILABLE | captured |  |
| hold-139 | MODEL_BAD_OUTPUT | captured |  |
| hold-140 | DUPLICATE | captured |  |
