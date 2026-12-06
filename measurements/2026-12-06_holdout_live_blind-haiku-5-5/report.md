# holdout run r20261206T204209Z

Mode: live. Label: blind-haiku-5-5. Commit: ed9ae8fd6ad6ea179f289a6b546be8dfc31ad877. Blind run.

| Check | Result |
|---|---|
| Lost messages | 0 of 136 |
| Messages in more than one place | 0 |
| PII values leaked | 0 of 28 planted (tables, responses and 360 model calls checked) |
| Failure cases captured | 7 / 7 runnable, 3 not run |
| Outbox rows without approval | 0 |
| Approval invariants (sequential and concurrent) | ok |
| Request without the webhook token refused | ok (status 403) |
| Contract violations | 0 |
| Accuracy | 100.0% (95% Wilson 97.1%-100.0%, n=130) |
| Macro-F1 | 100.0% |
| Latency p50 / p95 | 3.3582 / 4.7971 s (n=130) |
| Cost per 1,000 messages (claude-haiku-5-5) | 0.3925 USD (spent 0.0518 USD of 3.0; 130 messages priced) |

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
| hold-137 | MODEL_TIMEOUT | not_run | model faults run only against the mock |
| hold-138 | MODEL_UNAVAILABLE | not_run | model faults run only against the mock |
| hold-139 | MODEL_BAD_OUTPUT | not_run | model faults run only against the mock |
| hold-140 | DUPLICATE | captured |  |
