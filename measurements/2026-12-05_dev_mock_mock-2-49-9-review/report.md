# dev run r20261205T212636Z

Mode: mock. Label: mock-2-49-9-review. Commit: 6e6780710e7436a0fb157d3715d5ff9b6cfca2a0.

| Check | Result |
|---|---|
| Lost messages | 0 of 59 |
| Messages in more than one place | 0 |
| PII values leaked | 0 of 10 planted (tables, responses and 164 model calls checked) |
| Failure cases captured | 10 / 10 runnable, 0 not run |
| Outbox rows without approval | 0 |
| Approval invariants (sequential and concurrent) | ok |
| Request without the webhook token refused | ok (status 403) |
| Contract violations | 0 |
| Accuracy (not meaningful: mock model) | 88.0% (95% Wilson 76.2%-94.4%, n=50) |
| Macro-F1 (not meaningful: mock model) | 87.9% |
| Latency p50 / p95 (not meaningful: mock model) | 0.1167 / 0.1444 s (n=50) |

Gates failed: none

## Failure cases

| Case | Code | Result | Reason |
|---|---|---|---|
| dev-051 | INVALID_JSON | captured |  |
| dev-052 | MISSING_FIELD | captured |  |
| dev-053 | INVALID_FIELD | captured |  |
| dev-054 | EMPTY_TEXT | captured |  |
| dev-055 | EMPTY_TEXT | captured |  |
| dev-056 | TEXT_TOO_LONG | captured |  |
| dev-057 | MODEL_TIMEOUT | captured |  |
| dev-058 | MODEL_UNAVAILABLE | captured |  |
| dev-059 | MODEL_BAD_OUTPUT | captured |  |
| dev-060 | DUPLICATE | captured |  |
