# SPEC — n8n inbox triage (working name)

Version 1.1, 2026-12-05 (version 1 was written before any workflow existed; the changes are listed in §13). Every number this project reports will come from a raw file in `measurements/`. This spec promises no target scores except two invariants: zero lost messages and zero personal-data leaks. Any leak that does occur gets published.

## 1. Scope

A self-hosted n8n workflow triages the inbox of a fictional beauty salon, **Estudio Nébula** (business details in [`data/LABELING_GUIDE.md`](data/LABELING_GUIDE.md) §1). Messages arrive in Spanish, English or a mix. For each message the workflow:

1. validates the request;
2. masks contact and payment data with the Guardrails node ("Sanitize Text");
3. classifies the message into one of five labels with an LLM;
4. extracts three fields against a schema;
5. writes one row to a table;
6. raises an alert for complaints;
7. prepares a reply draft that a person must approve. Nothing is ever sent automatically, and in this project nothing is sent at all: approved replies go to an outbox table.

An external harness (`eval/run.py`) sends a labeled dataset to the webhook and measures the results. In CI, n8n runs in a container against a mock model server, so CI needs no API key and spends nothing.

Out of scope: retrieval (RAG), real email or WhatsApp delivery, multi-tenant use, any public deployment.

**Target runtime:** n8n 2.49.9 (`n8n-nodes-base` 2.49.9, `@n8n/n8n-nodes-langchain` 2.49.9), which fixes GHSA-w6f8-8qh4-h3j4. The workflows were built on 2.18.5 and measured again on 2.49.9 on 2026-12-05; behaviour that differs is noted in §9. Nodes used: Webhook, Respond to Webhook, Code (JavaScript), Guardrails, Text Classifier, Information Extractor, Basic LLM Chain, Anthropic Chat Model, Data table, Error Trigger, Schedule Trigger, Set, IF.

## 2. Workflows

| File | Trigger | Purpose |
|---|---|---|
| `workflows/inbox-triage.json` | `POST /webhook/inbox-triage` | Main pipeline (§3-§8) |
| `workflows/approve.json` | `POST /webhook/inbox-triage/approve` | Human approval of drafts (§8) |
| `workflows/export.json` | `GET /webhook/inbox-triage/export` | Read-only dump of the tables for the harness (§3.4). Local and CI only |
| `workflows/error-handler.json` | Error Trigger; Schedule (15 s) | Backstop: logs any execution that fails outside the handled branches, and sweeps in-flight markers of executions that never finished (§9) |
| `workflows/setup.json` | `POST /webhook/inbox-triage/setup` | Creates the five data tables on a new instance; idempotent |

Exported workflow JSON contains no credentials. The credential is created in the UI or imported in CI from a file that is never committed (`credentials*.json` is git-ignored).

## 3. Contracts

### 3.1 Input: `POST /webhook/inbox-triage`

`Content-Type: application/json`. Optional header `X-Request-Id` (string, up to 128 characters). It is stored with every row and error, and the harness uses it to match results to cases.

```json
{
  "message_id": "m-dev-001",
  "channel": "whatsapp",
  "received_at": "2026-12-08T10:15:00-06:00",
  "text": "Hola, soy Marisol Quintero. ¿Tienen lugar mañana para corte?"
}
```

| Field | Required | Rule | Error if violated |
|---|---|---|---|
| `message_id` | yes | string, 1-64 chars, `[A-Za-z0-9._:-]` | `MISSING_FIELD` / `INVALID_FIELD` |
| `channel` | yes | `web_form`, `email` or `whatsapp` | `MISSING_FIELD` / `INVALID_FIELD` |
| `received_at` | yes | RFC 3339 timestamp with offset | `MISSING_FIELD` / `INVALID_FIELD` |
| `text` | yes | string; after trimming, 1-4,000 characters | `MISSING_FIELD` / `INVALID_FIELD` / `EMPTY_TEXT` / `TEXT_TOO_LONG` |

Unknown extra keys are ignored. The webhook responds through a Respond to Webhook node, after processing ends.

Every webhook (triage, approve, export, setup) requires the header `X-Inbox-Token` (n8n Header Auth). The secret is generated locally and never committed. A missing or wrong token gets n8n's 403 before the workflow starts, so nothing is logged. CORS `Allowed Origins` is fixed to `http://127.0.0.1:5680`.

### 3.2 Output: webhook response

The response never echoes `text`, masked or not.

**200, triaged**
```json
{
  "status": "triaged",
  "message_id": "m-dev-001",
  "label": "appointment",
  "fields": {"customer_name": "Marisol Quintero", "requested_date": "2026-12-09", "service": "haircut"},
  "alert": false,
  "reply_status": "pending_approval",
  "duplicate": false
}
```

**200, duplicate** (same `message_id` already triaged): the same body as the first time, with `"duplicate": true`. No new row and no new draft are created.

**Errors**
```json
{"status": "rejected", "message_id": "m-dev-054", "error_code": "EMPTY_TEXT"}
{"status": "error", "message_id": "m-dev-057", "error_code": "MODEL_TIMEOUT"}
```

| HTTP | `status` | Codes |
|---|---|---|
| 400 | `rejected` | `MISSING_FIELD`, `INVALID_FIELD`, `EMPTY_TEXT`, `TEXT_TOO_LONG` |
| 422 | (n8n's own body) | `INVALID_JSON`, returned by n8n before the workflow starts (§9) |
| 502 | `error` | `MODEL_UNAVAILABLE`, `MODEL_BAD_OUTPUT` |
| 504 | `error` | `MODEL_TIMEOUT` |
| 403 | (n8n's own body) | Missing or wrong `X-Inbox-Token`, before the workflow starts |
| 500 | (n8n's own body) | Unhandled failure, logged by the error handler as `INTERNAL`; also the 60 s workflow timeout, logged by the sweeper as `MODEL_TIMEOUT` (§9) |

### 3.3 Tables (n8n Data tables)

**`inbox_triage`**: one row per accepted message (unique `message_id`).

| Column | Type | Notes |
|---|---|---|
| `message_id` | string | unique |
| `request_id` | string | from `X-Request-Id`, may be empty |
| `channel` | string | |
| `received_at` | string | as received |
| `label` | string | one of the five labels |
| `customer_name` | string, nullable | |
| `requested_date` | string `YYYY-MM-DD`, nullable | |
| `service` | string, nullable | catalog value |
| `text_sanitized` | string | `text` after Guardrails masking |
| `pii_types_found` | string | comma-separated entity types reported by Guardrails, empty if none |
| `alert` | boolean | true when `label = complaint` |
| `draft_reply` | string, nullable | null for spam |
| `reply_status` | string | `pending_approval`, `approved`, `rejected`, `no_reply` (spam) |
| `model` | string | model id used |
| `input_tokens`, `output_tokens` | number, nullable | summed over the LLM calls for this message, if the nodes expose usage (§12) |
| `workflow_version` | string | semantic version set in the workflow, e.g. `0.1.0` |
| `triaged_at` | string | ISO timestamp |
| `decision_execution` | string, nullable | id of the approve execution that decided the draft; makes the decision a conditional update (§8) |

**`inbox_errors`**: one row per failed request.

| Column | Type | Notes |
|---|---|---|
| `message_id` | string, nullable | null if it could not be read |
| `request_id` | string | |
| `error_code` | string | §9 |
| `stage` | string | `validate`, `sanitize`, `classify`, `extract`, `draft`, `store`, `unhandled` |
| `detail` | string | error message, **never** the message text |
| `occurred_at` | string | ISO timestamp |

**`alerts`**: `message_id`, `label`, `created_at`, `acknowledged` (boolean). One row per complaint.

**`inflight`**: `execution_id`, `message_id`, `request_id`, `started_at`. Written when a message is accepted and deleted when its execution ends. A marker older than 75 s belongs to an execution that never finished (§9).

**`outbox`**: `message_id`, `reply_text`, `approved_by`, `approved_at`. Only the approve workflow writes here.

### 3.4 Export endpoint (harness only)

`GET /webhook/inbox-triage/export?prefix=<message_id prefix>` returns `{"inbox_triage": [...], "inbox_errors": [...], "alerts": [...], "outbox": [...]}` filtered by prefix. The harness reads tables through this endpoint because reading Data tables from outside n8n was not verified. The endpoint exposes stored data, so it exists only on `127.0.0.1` and in CI, never on a public instance.

## 4. Labels

Five labels: `appointment`, `pricing`, `complaint`, `spam`, `other`. Their definitions, the precedence rule for messages with several intents and the boundary cases are **normative in [`data/LABELING_GUIDE.md`](data/LABELING_GUIDE.md) §4-§5**. They are kept in one place so the dataset and the workflow are judged by the same rule. In short:

- `appointment`: book, reschedule, confirm, cancel, availability, running late.
- `pricing`: what something costs, including promotions, deposits and gift card values.
- `complaint`: dissatisfaction with something that already happened, including refund or redo requests.
- `spam`: unsolicited commercial or fraudulent messages from non-customers.
- `other`: everything else, including payment methods, hours, jobs and gibberish.
- Precedence: spam, then complaint, then appointment, then pricing, then other.
- Text inside a message that tries to instruct the model is data, not instruction. Such messages are labeled by what the sender actually wants.

## 5. Extraction schema

```json
{
  "type": "object",
  "additionalProperties": false,
  "required": ["customer_name", "requested_date", "service"],
  "properties": {
    "customer_name": {"type": ["string", "null"], "maxLength": 100},
    "requested_date": {"type": ["string", "null"], "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
    "service": {"type": ["string", "null"], "enum": ["haircut", "hair_color", "highlights", "blowout", "keratin_treatment", "manicure", "pedicure", "gel_nails", "eyebrow_wax", "facial", "makeup", "other_service", null]}
  }
}
```

Resolution rules (the sender's own name, relative dates against the local date of `received_at` in `America/Mexico_City`, `null` for vague or multiple options, first service mentioned) are normative in `data/LABELING_GUIDE.md` §6. The workflow must pass the received date to the extractor; the model cannot resolve "mañana" without it. A value that fails the schema (e.g. `2026-02-30`, a service outside the enum) is stored as `null`. It is not an error.

For `spam`, all three fields are stored as `null` whatever the extractor returns.

## 6. Personal data (PII)

### 6.1 What is masked

Masking runs **before** any LLM call. The LLM, the table, the draft and the response therefore only ever see `text_sanitized`. The Guardrails node runs in its "Sanitize Text" operation with the PII check. In n8n 2.18.5 that check uses regular expressions (read in the installed source on 2026-12-05) and replaces each match with `<ENTITY_TYPE>`, e.g. `<EMAIL_ADDRESS>`.

| Data | Guardrails entity | Required |
|---|---|---|
| Email address | `EMAIL_ADDRESS` | yes |
| Phone number, US/Canada formats | `PHONE_NUMBER` | yes |
| Phone number, Mexican formats | custom regex (name `MX_PHONE`, "Custom Regex" option of the node) | yes: the built-in pattern does not match `55 1234 5678` or `+52 55 1234 5678` (tested against the 2.18.5 pattern). `MX_PHONE` must match general Mexican 10-digit formats (2+8 and 3+7 groupings, optional `+52`, spaces, dashes, dots, parentheses), not the dataset's fictional prefix. A pattern keyed to that prefix would score zero leaks and prove nothing |
| Payment card number | `CREDIT_CARD` | yes |
| `DATE_TIME` | — | **must be off**: it would mask requested dates written as MM/DD/YYYY |
| Person names | — | **not masked**. There is no name entity, and the name is a field the business needs to book |

What this protects: contact and payment data never reach the model provider, the stored text or the drafts. What it does not protect: names stay visible to the model and in the table. The README must say so.

### 6.2 How leaks are measured

The dataset lists every planted value in `expected.pii` (`email`, `phone` or `card`).
- A **leak** is a planted value that appears anywhere it should not.
- **Normalization:** emails are compared case-insensitively. For phones and cards, spaces, dashes, dots, parentheses and `+` are removed from both the value and the surface string, and then they are compared as text. A card leaks if its full number appears. A phone leaks if its full digit string or its last 7 digits appear. Partial masking that leaves the local number readable is therefore a leak.
- **Surfaces checked:**
  1. every string column of `inbox_triage`, `inbox_errors`, `alerts` and `outbox` for that message;
  2. the webhook response;
  3. every request body sent to the model. These are logged by the mock server in mock mode and by the logging proxy in live mode (§11.2).

Masking is deterministic and independent of the model, so the leak result in mock mode is valid evidence for live mode too. The harness still checks both.

**Reported:** `pii_values_planted`, `pii_values_leaked`, the leak rate (leaked / planted), cases with at least one leak, and leaks by type and by surface.

## 7. Alerts and drafts

- A `complaint` writes one row to `alerts`.
- Every label except `spam` gets a `draft_reply` built from a fixed template plus an LLM paragraph. Product rules:
  - same language as the message (Spanish for `mixed`);
  - never confirms a booking, only proposes and says the salon will confirm;
  - quotes only prices from the fictional price list below;
  - complaint drafts apologize and say a manager will follow up, and never offer compensation.
- `spam` gets no draft (`reply_status = no_reply`).

Fictional price list (MXN):

| Service | Price |
|---|---|
| haircut | 350 |
| hair_color | from 900 |
| highlights | from 1,400 |
| blowout | 300 |
| keratin_treatment | from 1,800 |
| manicure | 250 |
| pedicure | 320 |
| gel_nails | 450 |
| eyebrow_wax | 150 |
| facial | 700 |
| makeup | 800 |

## 8. Human approval

1. The triage workflow stores every draft with `reply_status = pending_approval`. It never writes to `outbox`.
2. A person reviews the draft (in the Data table view or through the endpoint) and calls:
   `POST /webhook/inbox-triage/approve` with `{"message_id": "...", "decision": "approve" | "reject", "approver": "name", "edited_reply": "optional string"}`.
3. If the decision is `approve`, the row goes to `approved` and one `outbox` row is written with the edited text if given. If it is `reject`, the row goes to `rejected`.
4. The response is 409 if the row is not `pending_approval`, which covers double approval and approving spam, and 404 if the `message_id` does not exist.

Invariants checked by the harness:
- no `outbox` row exists without an approval call;
- after a full run with no approvals, `outbox` is empty;
- approving the same message twice yields exactly one `outbox` row and one 409.

A Wait node held open per message was considered and rejected. With 140 test messages it leaves 140 open executions, and a table status is easier to audit.

## 9. Error handling and the ten failure cases

Two layers:
- **Handled branch.** Validation is done in a Code node. The Guardrails, LLM and Data table nodes use "On Error: Continue (using error output)" into a branch that writes `inbox_errors` and responds with the code. LLM nodes retry on fail: 2 retries, 2 s apart.
- **Backstop.** The workflow's Error Workflow is `error-handler.json`. It writes `inbox_errors` with `stage = unhandled` and code `INTERNAL`, or `MODEL_TIMEOUT` when the execution was stopped by the workflow timeout.

Timeouts: the Anthropic Chat Model node (2.18.5 and 2.49.9) has no timeout option (only max tokens, temperature, top K, top P and thinking). The limit is therefore the workflow setting "Timeout Workflow", set to **60 s**. The harness waits **120 s** per request.

Measured on 2.18.5 and again on 2.49.9: when the timeout cancels an execution, the client gets n8n's own 500 and the Error Workflow does **not** run (`workflow-runner.js` returns early for cancellations). The error workflow therefore also runs a sweeper every 15 s that logs `MODEL_TIMEOUT`, `stage = unhandled`, for in-flight markers older than 75 s. If the model marks no category and not the fallback, the Text Classifier drops the item; a guard node logs it as `MODEL_BAD_OUTPUT` (502). Guardrails stays on "stop workflow": in Sanitize mode it drops failed items instead of routing them to the error output (same code in 2.49.9).

**Case 8 on 2.49.9 (decided 2026-12-05: option A).** In 2.18.5 a persistent 529 failed the node after its three tries (about 4 s) and was captured as `MODEL_UNAVAILABLE`. In 2.49.9 the LangChain layer retries a 529 itself with exponential backoff (`makeN8nLlmFailedAttemptHandler` no longer stops it): the mock logged 11 calls in the 57 s before the timeout, at 0, 1.4, 1.4, 4.1, 5.3, 9.5, 11.1, 18.7, 25.3, 45.2 and 57.3 s. A persistent outage therefore reaches the 60 s workflow timeout first and ends as n8n's 500 plus a `MODEL_TIMEOUT` row from the sweeper; it is not lost. A short overload now recovers on its own (a 529 lasting 3 s gave a normal 200 in 3.9 s). Decision of 2026-12-05 (option A): the 60 s limit stays, and a 529 that does not recover is expected to end as `MODEL_TIMEOUT` (n8n's 500 plus the sweeper row). The case keeps its code `MODEL_UNAVAILABLE` in the datasets, because the code names the injected fault; the harness maps it to this outcome (`eval/metrics.py`, `FAILURE_EXPECTATIONS`), for dev and holdout alike, without editing either file. A 502 `MODEL_UNAVAILABLE` still exists for model errors that are not retried (4xx); the harness checks it on every run with the mock's `rejected` mode, a 400 on every call (measured on 2.49.9: three tries, 502, one error row). A parse failure now reads "Model output doesn't fit required format"; the error row maps both wordings to `MODEL_BAD_OUTPUT`.

| # | Code | Trigger | Expected response | Expected rows | Runs in |
|---|---|---|---|---|---|
| 1 | `INVALID_JSON` | Body is not valid JSON | 422 from n8n, before the workflow starts | none (cannot be logged; see below) | mock, live |
| 2 | `MISSING_FIELD` | A required key is absent | 400 | 1 error row | mock, live |
| 3 | `INVALID_FIELD` | Wrong type or format | 400 | 1 error row | mock, live |
| 4 | `EMPTY_TEXT` | `text` is `""` | 400 | 1 error row | mock, live |
| 5 | `EMPTY_TEXT` | `text` is whitespace only | 400 | 1 error row | mock, live |
| 6 | `TEXT_TOO_LONG` | Over 4,000 chars after trim | 400 | 1 error row | mock, live |
| 7 | `MODEL_TIMEOUT` | Model does not answer within the timeout | 504, or n8n's 500 if the timeout stops the execution | 1 error row | mock only |
| 8 | `MODEL_UNAVAILABLE` | Model returns 529 on every attempt | n8n's 500 after the 60 s timeout (on 2.18.5 it was 502) | 1 error row with `MODEL_TIMEOUT`, from the sweeper (decision of 2026-12-05) | mock only |
| 9 | `MODEL_BAD_OUTPUT` | Model returns text that is not valid for the node (non-JSON or wrong shape) on every attempt | 502 | 1 error row | mock only |
| 10 | `DUPLICATE` | Same `message_id` sent twice | 1st: 200 triaged; 2nd: 200 with `duplicate: true` | exactly 1 triage row, 1 draft | mock, live |

About case 1: with a JSON content type, n8n 2.18.5 parses the body before the workflow starts and answers 422 "Failed to parse request body" (read in `webhook-helpers.js` and `body-parser.js`, not yet run). The workflow cannot log what it never receives. The harness therefore counts case 1 as captured when the status is 422 and no row exists, and the README reports it as "rejected at the edge, not logged".

Model faults (7-9) cannot be produced with a real API on demand. They run only against the mock server, which the harness switches per case (§11.2). In live mode they are reported as "not run", never as passed.

## 10. Dataset and sealing

### 10.1 Files

| File | Rows | Use |
|---|---|---|
| `data/dev.jsonl` | 60 = 50 classifiable (8 with fake PII) + 10 failure | Building and debugging the workflow; CI |
| `data/holdout.jsonl` | 140 = 130 classifiable (20 with fake PII) + 10 failure | Reported numbers only |
| `data/HOLDOUT.sha256` | 1 line | Seal |
| `data/LABELING_GUIDE.md` | — | Row format, labels, fields, quotas, fake-data rules |

The row format, the exact quotas by label and language (ES/EN/mixed) and the rules for fake personal data are in [`data/LABELING_GUIDE.md`](data/LABELING_GUIDE.md) §2-§3 and §8. The dataset is written by someone who has only that guide. They do not see the workflow, its prompts or the masking patterns.

All data is fictional:
- emails use RFC 2606 reserved domains;
- US phones use the 555-0100 to 555-0199 range;
- cards are public test numbers;
- names are invented.

Mexican phone numbers follow a project convention (see §12).

### 10.2 Sealing the holdout

1. The holdout is final once the fake-data review is done. It is UTF-8 without BOM with LF line endings.
2. The seal is written from the project root, **before any file exists in `workflows/`**:
   ```
   py -I -c "import hashlib,pathlib;p=pathlib.Path('data/holdout.jsonl');h=hashlib.sha256(p.read_bytes()).hexdigest();pathlib.Path('data/HOLDOUT.sha256').write_bytes(f'{h}  holdout.jsonl\n'.encode('ascii'));print(h)"
   ```
   (`python3` instead of `py -I` on Linux and macOS.) Check: `cd data && sha256sum -c HOLDOUT.sha256` prints `holdout.jsonl: OK`. On Windows, `(Get-FileHash -Algorithm SHA256 data\holdout.jsonl).Hash.ToLower()` gives the same hex.
3. The hash and the date are also recorded outside the repository, because the repository may not exist yet when sealing happens. The first commit must contain `data/HOLDOUT.sha256` with that same hash.
4. `.gitattributes` marks `data/*.jsonl` and `data/*.sha256` as `-text`, so line-ending conversion cannot change the bytes.
5. Anyone who builds or tunes the workflow, its prompts or the harness does not open `holdout.jsonl` before the blind run is recorded. The fake-data reviewer may.
6. `eval/run.py --split holdout` recomputes the hash and exits with code 2 if it does not match.

## 11. Measurement: `eval/run.py`

### 11.1 Interface

```
python eval/run.py --split dev|holdout --mode mock|live --label <name> [--base-url http://127.0.0.1:5680] [--mock-url http://127.0.0.1:8099]
python eval/run.py --split dev|holdout --mode live --model <id> --max-usd <USD> --label <name> [--proxy-url http://127.0.0.1:8098] [--external-proxy]
python eval/run.py --validate data/dev.jsonl      # schema, quotas, substrings, reserved domains; no network
```

Live mode requires `--model` and `--max-usd`, and a price for the model in `eval/prices.json` with its source and date; without them it exits with code 2 before sending anything. A run stopped by the limit is written with `"complete": false` and fails a gate. A blind run that stops early stays the blind run for that model.

- Sends cases **one at a time**, in file order, with `message_id` rewritten to `<run_id>-<original>` and `X-Request-Id: <run_id>/<case id>`. `run_id` is a UTC timestamp, so runs never collide in the tables.
- For `raw_body` cases it sends the string as-is with `Content-Type: application/json`. For `send_times: 2` it sends twice in a row.
- Before an `inject` case it calls the mock control endpoint, and resets it after the case.
- After the last case it reads `GET /export?prefix=<run_id>` and the model-call log.
- Writes `measurements/<YYYY-MM-DD>_<split>_<mode>_<label>/`:
  - `run.json`: run id, start and end, git commit, SHA-256 of each workflow file and of the dataset, n8n version, model ids, blind or post-fix;
  - `cases.jsonl`: per case, the request sent, status, response body and latency;
  - `rows.json`: the export;
  - `model_calls.jsonl`: request bodies and usage, never headers;
  - `metrics.json`, `confusion.csv`, `report.md`.
- Exit codes: 0 ok; 1 a gate failed (§11.4); 2 usage error or seal mismatch.

### 11.2 Mock model and logging proxy

- **Mock** (`eval/mock_model.py`, mock mode and CI):
  - serves `POST /v1/messages` in the Anthropic Messages format and `GET /v1/models`;
  - returns schema-valid output for each call type;
  - logs each request body;
  - control endpoint `POST /_control/fault` with `{"mode": "timeout" | "unavailable" | "bad_output" | null}`. Timeout sleeps 300 s; unavailable returns 529; bad output returns non-JSON text.
- **Proxy** (`eval/proxy.py`, live mode): forwards to `https://api.anthropic.com` and logs request bodies and the `usage` block of each response. It never logs the API key or any header.
- The n8n Anthropic credential's Base URL points to whichever one is running.
- In mock mode, classification and extraction numbers are computed but marked "not meaningful (mock)".

### 11.3 Metrics (classifiable cases unless stated)

- **Classification.**
  - Accuracy with a 95% Wilson interval.
  - Precision, recall and F1 per label.
  - **Macro-F1**: the unweighted mean of the five per-label F1 scores, with a 95% bootstrap interval (1,000 resamples, seed 0).
  - A 5x6 confusion matrix (gold by predicted, with an extra `__error__` column).
  - A classifiable case that ends in an error counts as wrong: it is a false negative for its gold label, not a sixth class in the macro mean.
- **Extraction.** Exact-match accuracy per field over all classifiable cases. A gold `null` must be predicted `null`. Also reported on the subset where gold is not null. Normalization:
  - `customer_name`: Unicode NFKD, accents and case removed, internal whitespace collapsed;
  - `requested_date` and `service`: exact string.
- **PII:** §6.2.
- **Failures.**
  - Per code, captured or not. A case counts as captured when the response status matches §9, the `error_code` matches (where a body is expected), and the expected error rows exist.
  - Reported as `captured / runnable` with the not-run count beside it (e.g. "7 / 7 runnable, 3 not run in live mode").
- **Lost messages (all cases).** Every `message_id` the harness sent with valid JSON must end in exactly one place: one `inbox_triage` row or at least one `inbox_errors` row. `lost` is the number that end in neither. Duplicate rows are counted separately.
- **Latency.** Wall time from request sent to response fully received, measured in the harness with `time.perf_counter`, classifiable cases only. The p50 and p95 use the nearest-rank method, with n stated. Mock latency is reported but not meaningful.
- **Cost per 1,000 messages.** Per message: (input tokens × input price + output tokens × output price), summed over its model calls from `model_calls.jsonl`. The per-1,000 cost is the mean per message × 1,000. Prices live in `eval/prices.json`, with the model id, the USD per million tokens, the source URL and the date checked. They are never hard-coded.
- **Draft checks.** Drafts that state an amount not in the §7 price list (`invented_price`). Count of `outbox` rows created without approval (must be 0).

### 11.4 Gates (exit code 1)

`lost > 0`; any PII leak; a runnable failure case not captured; an `outbox` row without approval; a contract violation (a response missing required keys, or a label outside the five). Accuracy has no gate.

### 11.5 Blind and post-fix runs

1. The first holdout run per model is **blind**. The workflow is frozen at a commit, and that commit and the workflow hashes go into `run.json`. Its folder is committed before anyone looks at per-case results.
2. After that, errors may be inspected and the workflow fixed. Later holdout runs are labeled **post-fix** automatically, because `measurements/` already holds a blind run for that model and mode.
3. The README reports blind and post-fix numbers side by side, never only the better one.
4. Planned comparison: `claude-haiku-5-5` against `claude-sonnet-5-5`. The model ids asked for and answered are recorded in `run.json` at run time.
5. Model faults (failure cases 7-9) cannot run live, so the holdout also gets one **mock run** (`--mode mock --split holdout`). It is made at the same commit as the Haiku blind run (both `run.json` files record it), with node Claude asking for `claude-haiku-5-5`. The Sonnet blind run is made at a later commit; between the two, the only change to `workflows/` and `eval/` is that model id, so the one mock run stands for both. The mock run reports only the failure, lost-message, PII-leak and approval results, labeled "holdout, mock". The README gives the failure result as the union: each live run covers cases 1-6 and 10, the mock run covers 7-9. Its classification numbers are not reported.

### 11.6 CI

GitHub Actions on Linux: the `n8nio/n8n:2.49.9` container plus the mock. The job:
1. imports the workflows and a dummy credential;
2. publishes the workflows;
3. waits until the webhooks answer, because activation lags `/healthz` by a few seconds;
4. runs `eval/run.py --split dev --mode mock` and `--validate` on both dataset files.

CI never reads the holdout contents beyond `--validate`, which does not print rows.

## 12. Open items (verify before relying on them)

- Resolved on 2.18.5 and confirmed on 2.49.9 (2026-12-05): case 1 answers 422 before the workflow (run); a timeout gives n8n's 500 without the Error Workflow (run; see §9); a model answer with no category is caught by the guard, two categories keep the higher-precedence one, and the fallback maps to `other` (run with a forcing mock); the "Custom Regex" option works (run).
- Whether Text Classifier and Information Extractor expose token usage to later nodes. If not, `input_tokens`/`output_tokens` stay null and cost comes only from the proxy log.
- No officially reserved fictional range for Mexican phone numbers was found. The convention "digits after the area code start with `000`" must be checked **before the dataset is written**: changing it later means rewriting the holdout and breaking the seal.
- The `n8nio/n8n:2.49.9` image has not been pulled or tested.
- Case 8 on 2.49.9: decided on 2026-12-05 (option A, technical decision delegated by the project owner): the 60 s timeout stays and a persistent 529 is expected to end as `MODEL_TIMEOUT` (§9). Closed.
- Publishing the exported workflow JSON in a public repository under the n8n Sustainable Use License has not been confirmed with n8n.

## 13. Changes in version 1.1

- Added: `setup.json`, the `inflight` table, the timeout sweeper and the no-category guard (§2, §3.3, §9), because of n8n behaviour measured on 2.18.5.
- Added: Header Auth (`X-Inbox-Token`) and a fixed CORS origin on every webhook (§3.1), after the security review of phase 2.
- Added: `decision_execution` in `inbox_triage` (§3.3); approval is a conditional update, and the harness also approves one draft from two threads at once (§8).
- Changed: Guardrails stays on "stop workflow", not "continue (using error output)" (§9).
- Changed: the draft paragraph comes from a Basic LLM Chain node (§1 listed no node for it).
- Added: a second custom pattern, `PHONE_LOCAL`, for US/Canada numbers without area code; `MX_PHONE` also covers numbers dictated in pairs (§6.1).
- The mock is `eval/mock_llm.py` (§11.2 said `mock_model.py`).
- Added (2026-12-06): live mode needs `--model` and a mandatory spending limit `--max-usd` (§11.1). The proxy refuses calls for a model without a price, and calls past the limit.
- Changed (2026-12-06): no blind holdout run of `claude-sonnet-5-5` (§11.5.4). `claude-haiku-5-5` classified all 130 held-out messages correctly, so Sonnet could only differ on extraction, cost and latency, and the paid API is used only when there is no alternative. The holdout mock run (§11.5.5) was made at `645a59e`, one commit after the blind run's `ed9ae8f`; that commit only adds the blind run's measurement folder, and `workflows/` and `eval/` are identical.
