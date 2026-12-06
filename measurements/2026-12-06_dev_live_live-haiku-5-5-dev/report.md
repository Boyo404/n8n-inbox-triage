# dev run r20261206T203906Z

Mode: live. Label: live-haiku-5-5-dev. Commit: 128922e046debc3f0f933793f6fd81546d5206c8.

| Check | Result |
|---|---|
| Lost messages | 0 of 56 |
| Messages in more than one place | 0 |
| PII values leaked | 0 of 10 planted (tables, responses and 142 model calls checked) |
| Failure cases captured | 7 / 7 runnable, 3 not run |
| Outbox rows without approval | 0 |
| Approval invariants (sequential and concurrent) | ok |
| Request without the webhook token refused | ok (status 403) |
| Contract violations | 0 |
| Accuracy | 100.0% (95% Wilson 92.9%-100.0%, n=50) |
| Macro-F1 | 100.0% |
| Latency p50 / p95 | 3.33 / 3.9828 s (n=50) |
| Cost per 1,000 messages (claude-haiku-5-5) | 0.3802 USD (spent 0.0198 USD of 1.0; 50 messages priced) |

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
| dev-057 | MODEL_TIMEOUT | not_run | model faults run only against the mock |
| dev-058 | MODEL_UNAVAILABLE | not_run | model faults run only against the mock |
| dev-059 | MODEL_BAD_OUTPUT | not_run | model faults run only against the mock |
| dev-060 | DUPLICATE | captured |  |
