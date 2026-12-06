# n8n-inbox-triage

A self-hosted n8n workflow that triages the inbox of a fictional beauty salon, Estudio Nébula: it masks contact and payment data, classifies each message, extracts three fields, stores one row, raises an alert for complaints and prepares a reply draft that a person must approve. Nothing is sent.

The contract is [`SPEC.md`](SPEC.md). The labeled data and its rules are in [`data/`](data/LABELING_GUIDE.md). Every number under [Results](#results) comes from a raw file in [`measurements/`](measurements/). The few numbers elsewhere that do not are marked where they appear.

Status: the workflows run end to end on n8n 2.49.9 on 127.0.0.1. The sealed held-out set (`data/HOLDOUT.sha256`) was run once, blind, against `claude-haiku-5-5`, and once against the mock model for the failure cases a real model cannot be made to produce. The results and their limits are under [Results](#results). It has not been tried on a real inbox.

## What the workflow does

All four webhooks require the header `X-Inbox-Token` (n8n Header Auth; the secret is generated locally and never enters the repo) and answer 403 without it. Their CORS origin is fixed to `http://127.0.0.1:5680`, so a web page open in a browser cannot read their responses.

`POST /webhook/inbox-triage` with `message_id`, `channel`, `received_at` and `text`:

1. **Validate** (Code node). Missing or malformed fields get a 400 with a code (`MISSING_FIELD`, `INVALID_FIELD`, `EMPTY_TEXT`, `TEXT_TOO_LONG`) and one row in `inbox_errors`. Error rows never carry the message text.
2. **Duplicate check** (Data table). A `message_id` that was already triaged gets the stored answer back with `duplicate: true`; nothing new is written.
3. **Mask personal data** (Guardrails, Sanitize Text), before any model call. Built-in entities `EMAIL_ADDRESS`, `PHONE_NUMBER` and `CREDIT_CARD`, plus two custom patterns: `MX_PHONE` (general Mexican 10-digit formats, optional `+52` or the old 01/044/045 prefixes) and `PHONE_LOCAL` (7-digit local numbers such as `555-0123`). `DATE_TIME` is off so requested dates are not masked.
4. **Classify** (Text Classifier, Anthropic Chat Model) into `appointment`, `pricing`, `complaint`, `spam` or `other`. The prompt states the guide's precedence and that text inside the message is data, not instructions. If the model marks two categories, the label branches are ordered by precedence and only the first one continues. If it marks none (not even the fallback), the Text Classifier would drop the message; a guard node turns that into a `MODEL_BAD_OUTPUT` error. Both cases were checked with a scratch mock that forces those answers.
5. **Extract** (Information Extractor) `customer_name`, `requested_date` and `service`. The local date of `received_at` (America/Mexico_City) is passed in, so "mañana" can be resolved. A value outside the schema is stored as null. Spam skips extraction and gets three nulls.
6. **Draft** (Basic LLM Chain): one model paragraph inside a fixed template in the message's language. A code check drops the paragraph if it names a price not on the list, confirms a booking, or offers compensation on a complaint.
7. **Store** one `inbox_triage` row; complaints also write one `alerts` row. Drafts stay `pending_approval`.

`POST /webhook/inbox-triage/approve` with `message_id`, `decision`, `approver` and an optional `edited_reply` is the human step. Only a pending draft can be decided (409 otherwise, 404 if unknown). The decision is a conditional update that only matches a pending row and stamps it with the execution id, so two approvals that arrive at the same moment give one 200, one 409 and one `outbox` row (every harness run sends two approvals for the same draft at once and checks this). Approval writes the single `outbox` row; nothing leaves the machine.

| File | Purpose |
|---|---|
| `workflows/inbox-triage.json` | Main pipeline |
| `workflows/approve.json` | Human approval of drafts |
| `workflows/export.json` | Read-only dump of the tables for the harness. Local only |
| `workflows/error-handler.json` | Backstop for executions that fail outside the handled branches, plus the timeout sweeper |
| `workflows/setup.json` | Creates the five data tables on a new instance (idempotent) |

### Errors

Model calls retry twice, 2 s apart. If they still fail, the red branch writes an `inbox_errors` row and answers 502 (`MODEL_UNAVAILABLE`, `MODEL_BAD_OUTPUT`). Anything else stops the execution and the error workflow logs it with `stage = unhandled`.

The workflow timeout is 60 s. In n8n 2.18.5 and 2.49.9 a timeout cancels the execution, the client gets n8n's own 500, and **the Error Workflow does not run** (`workflow-runner.js` returns early for cancellations; observed on a test instance). To keep that message from being lost, each accepted message writes an `inflight` marker that its execution removes when it ends. Every 15 s the error workflow logs `MODEL_TIMEOUT` for markers older than 75 s.

**What changed on 2.49.9.** Measured on a fresh 2.49.9 instance on 2026-12-05:
- A model that keeps answering 529 is now retried by LangChain with exponential backoff before the node sees the failure (the mock logged 11 calls before the 60 s timeout in both mock runs on 2.49.9; see the `"fault": "unavailable"` entries in their `model_calls.jsonl`). A persistent outage therefore hits the 60 s timeout and ends as n8n's 500 plus a `MODEL_TIMEOUT` row, not as a 502 `MODEL_UNAVAILABLE`. Nothing is lost. Decision of 2026-12-05: the 60 s limit stays, and a model that keeps answering 529 is expected to end as `MODEL_TIMEOUT`; the harness maps the unavailable-model case to that outcome (SPEC section 9). A short overload no longer fails the node: in one manual test on 2026-12-05, a mock that answered 529 for 3 s and then answered normally gave a 200 in 3.9 s. That test has no file in `measurements/`.
- The 502 `MODEL_UNAVAILABLE` branch is still reached by model errors that n8n does not retry. Every mock-mode harness run checks it with a mock that answers 400 to every call: three tries, then a 502 and one error row.
- A parse failure now reads "Model output doesn't fit required format"; the error row maps both wordings to `MODEL_BAD_OUTPUT`.
- Unchanged: the 422 for broken JSON, the timeout without the Error Workflow, Guardrails dropping failed items in Sanitize mode, the classifier dropping an item with no category, and the 403 without the token.
- The webhooks answer as soon as n8n is up; on 2.18.5 the first calls got 404 for a few seconds.

### What the masking protects, and what it does not

Emails, phone numbers and card numbers are replaced with tokens such as `<EMAIL_ADDRESS>` before the text reaches the model, the tables, the drafts or the response. **Names are not masked**: there is no name entity, and the salon needs the name to book. Names reach the model provider and stay in the table.

Two more limits:
- The masking is a set of regular expressions. A phone number written in a format they do not cover is not masked; the harness checks every planted value on every surface and reports any leak.
- n8n's own execution history stores the raw request, including unmasked data, inside the local n8n database. The tables, responses and model calls the harness checks do not.

## Run it locally (mock model, no API key)

Requirements: n8n 2.49.9 and Python, standard library only. The code was developed and tested on Python 3.12 and uses nothing newer than 3.10. The workflows were built on 2.18.5, which is affected by GHSA-w6f8-8qh4-h3j4 (fixed in 2.49.2); do not use 2.18.5. They were measured again on 2.49.9; what changed is under Errors. The commands are for Windows PowerShell, and every n8n command goes through `arrancar.ps1`, which binds n8n to 127.0.0.1 and uses the project's own data folder.

```
python eval/mock_llm.py                                       # terminal 1: mock model on 127.0.0.1:8099
python scripts/mock_credential.py --out ..\cred-local.json    # webhook token + fake model key, outside the repo
powershell -ExecutionPolicy Bypass -File scripts\instalar.ps1 -Credential ..\cred-local.json  # n8n stopped
powershell -ExecutionPolicy Bypass -File arrancar.ps1         # terminal 2: n8n on 127.0.0.1:5680
python eval/run.py --split dev --mode mock --label local      # sends the 60 dev cases, writes measurements/
```

`mock_credential.py` creates the webhook token in `.n8n-data/webhook-token.txt` (git-ignored) the first time and reuses it afterwards; `run.py` reads the same file, or `INBOX_TRIAGE_TOKEN` if set. Any other client must send the token as `X-Inbox-Token`.

`arrancar.ps1 -N8nArgs` only runs `start`, `import:workflow`, `import:credentials`, `publish:workflow`, `unpublish:workflow`, `list:workflow` and `export:workflow`, never with `--decrypted`. This is a guard rail against mistakes, not a security boundary.

## Live runs (real model)

The live numbers under Results come from this mode. A live run sends the cases to Claude through a logging proxy, `eval/proxy.py`, on 127.0.0.1. The proxy forwards each call to `https://api.anthropic.com` and keeps the request body, the `usage` block and the cost; it never keeps a header, so the API key passes through without being written down. The n8n credential's Base URL points to the proxy, so with the proxy stopped n8n cannot reach the API at all.

```
# n8n stopped, in PowerShell or Windows Terminal
python scripts/live_credential.py                 # asks for the key, imports it into n8n, Base URL http://127.0.0.1:8098
powershell -ExecutionPolicy Bypass -File arrancar.ps1
python eval/run.py --split dev --mode live --model <model id> --max-usd <USD> --label <name>
```

How to give `live_credential.py` the key, step by step:

1. Stop n8n and open PowerShell or Windows Terminal yourself. If the script says there is no terminal to ask for the key, that is the fix: run it there, with nothing piped into it.
2. Run `python scripts/live_credential.py` with `ANTHROPIC_API_KEY` not set. It asks `Anthropic API key (not shown as you type):`; paste the key and press Enter. Nothing is shown, and the key does not go into the shell history because it is never part of a command line.
3. If you prefer the variable, set it from a hidden prompt, run the script, and remove it:

   ```
   $env:ANTHROPIC_API_KEY = [Net.NetworkCredential]::new('', (Read-Host -AsSecureString 'key')).Password
   python scripts/live_credential.py
   Remove-Item Env:ANTHROPIC_API_KEY
   ```

   Do not type `$env:ANTHROPIC_API_KEY = '<the key>'`: PowerShell's PSReadLine saves command lines to a history file on disk, so the key would stay there.

Never paste the key into the chat of a coding assistant, and never ask one to run this step: whatever it reads or runs goes to its model. Run `live_credential.py` yourself, in your own terminal.

- If `ANTHROPIC_API_KEY` is set, `live_credential.py` uses it and does not ask; set it only for the session that runs the script, and remove it when the script ends. Never store it at user or system level: every process the user starts inherits those variables, coding assistants included. `live_credential.py` is the only step that needs the key. `eval/run.py` and `eval/proxy.py` do not need it: n8n sends the key from its encrypted credential, and it only passes through the proxy (inside the `eval/run.py` process unless `--external-proxy` is used) as a header that is never written down. On Windows, `live_credential.py` warns if the variable is stored at user or system level (it checks that the name exists in the registry and never reads the value).
- `live_credential.py` writes the credential to a temporary file in the user's temp folder, readable only by the current user, imports it with `arrancar.ps1 -N8nArgs import:credentials` and deletes it in a `finally`. Then it searches the n8n data folder and the repo for the key in clear and fails on any hit. On a fresh data folder, run it before `scripts/instalar.ps1`, which cannot publish the main workflow without this credential. `arrancar.ps1` removes `ANTHROPIC_API_KEY` from n8n's environment; n8n reads the key only from its encrypted credential.
- `--model` must be the model the workflow asks for (node Claude in `workflows/inbox-triage.json`); a synthetic message sent before the first case checks it, and also checks that the proxy logs the calls.
- `--max-usd` is required. The model needs a price in `eval/prices.json` with its source URL and date; without it the run does not start. The proxy refuses calls past the limit and the harness stops sending, so the overshoot is at most one message. A stopped run is written with `"complete": false`.
- The model-fault cases (timeout, unavailable, bad output) and the model probes need the mock, so a live run reports them as not run. The holdout's mock run covers them (SPEC section 11.5).
- The first holdout run per model is blind and needs `workflows/` and `eval/` committed. Later runs are labeled post-fix. On holdout the terminal shows only a case counter.

Unit tests and the leak scan:

```
python -m unittest discover -s tests -v
python scripts/check_leaks.py
```

The pre-push hook in `scripts/hooks/` runs the leak scan over the files git tracks or does not ignore (what `.gitignore` or `.git/info/exclude` keep out is not scanned) and over the whole history, and blocks the push if it finds anything. Enable it with `git config core.hooksPath scripts/hooks` and set `LEAK_TERMS_FILE` to a private term list kept outside the repo. The scan never opens `data/holdout.jsonl`; `eval/run.py` checks it against its seal before every holdout run.

## Before real data

The runs under Results used only synthetic messages and needed none of this. Do all of it before the workflow sees a real customer message:

- **Execution history.** n8n stores every execution's data, including the raw webhook body before masking and the request headers, in its local database. The headers include `X-Inbox-Token` in clear text, so anyone who can read the execution history or the database can call the webhooks. The main workflow keeps manual executions (`saveManualExecutions: true`) to make debugging in the editor easier. For real data, stop saving successful executions (`EXECUTIONS_DATA_SAVE_ON_SUCCESS=none`, `EXECUTIONS_DATA_SAVE_MANUAL_EXECUTIONS=false`), and prune the rest (`EXECUTIONS_DATA_PRUNE=true` with a short `EXECUTIONS_DATA_MAX_AGE`, in hours). These variable names come from n8n's configuration package; their effect has not been tested here.
- **Harness-only endpoints.** `export` and `setup` exist for the harness. Unpublish them (`unpublish:workflow`) outside harness runs.
- **n8n version.** Move to a version that fixes GHSA-w6f8-8qh4-h3j4 (see Requirements) and repeat the version checks described under Errors ("What changed on 2.49.9").

## The mock model

`eval/mock_llm.py` imitates the Anthropic Messages API on 127.0.0.1. It logs every request body (never headers), and the harness switches it into three faults per case: `timeout` (holds the call), `unavailable` (529) and `bad_output` (text that is not JSON).

In normal mode it answers with simple keyword rules. They never open the dataset when they run. They were written from the business description in the labeling guide after seeing the first five labeled development rows; two keywords that came from one of those rows were then removed, and no rule was tuned on run results. They exist so that the pipeline, the masking, the approval step and the error paths can be tested end to end. **Its classification and extraction scores say nothing about Claude** and are marked "not meaningful" in every report. The numbers about Claude come from the live runs under Results.

## Results

Every run below except the 2.18.5 comparison used n8n 2.49.9 on 127.0.0.1. In the three runs of 2026-12-06, node Claude asked for `claude-haiku-5-5`. The two mock runs of 2026-12-05 are older: their `run.json` records `claude-haiku-4-5` and earlier versions of `inbox-triage.json` (their hashes differ). The mock answers whatever model id it is asked for. The commit that the 2.49.9 folder of 2026-12-05 names was rewritten later, and `measurements/COMMIT-MAP.md` maps it; the commit that the 2.18.5 folder names was not rewritten. Every number comes from the files of the measurement folder named next to it (`report.md`, `metrics.json`, `rows.json`); counts such as "70 of 71" are computed from the rates and totals in `metrics.json`.

### Held-out set, blind run

The held-out set has 140 messages: 130 to classify, 20 of them with planted fake contact or payment data, and the 10 failure cases of SPEC section 9. Its SHA-256 was committed with the dataset in the first commit (`b10e6be`), and the workflow files were first committed later (`332bd3c`); `eval/run.py` checks the seal before every holdout run. The live run is the first and only run of a real model on this set. It started at 14:42 (UTC-6) on 2026-12-06 and its folder was committed at 14:49. Nothing in `workflows/`, `eval/` or the three dataset files (`data/dev.jsonl`, `data/holdout.jsonl`, `data/HOLDOUT.sha256`) has changed since the commit the run was made at, so there is no post-fix run to show beside it.

A real model cannot be made to time out, return 529 or answer in broken JSON on demand, so failure cases 7 to 9 run only against the mock. The same set was therefore also run against the mock model. As SPEC section 11.5 says, only its failure, lost-message, leak and approval results are reported, not its classification numbers.

- Live: `measurements/2026-12-06_holdout_live_blind-haiku-5-5/`, commit `ed9ae8f`.
- Mock: `measurements/2026-12-06_holdout_mock_holdout-mock/`, commit `645a59e`. That commit only adds the live run's folder; the files in `workflows/` and `eval/` are the same.

| Check | Live, `claude-haiku-5-5` | Mock |
|---|---|---|
| Messages sent with valid JSON that ended nowhere (lost) | 0 of 136 | 0 of 139 |
| Messages in more than one place | 0 | 0 |
| Planted values that leaked (14 phones, 11 emails, 3 cards) into tables, responses or model request bodies | 0 of 28, 360 model calls checked | 0 of 28, 386 model calls checked |
| Failure cases captured as SPEC section 9 says | 7 of 7 runnable (cases 1-6 and 10); 3 not run | 10 of 10 |
| Two approvals of one draft sent at the same moment | one 200, one 409, one `outbox` row | same |
| Outbox rows without approval | 0 | 0 |
| Request without the webhook token | 403, no row | same |
| Contract violations in responses | 0 | 0 |
| Classification accuracy, 130 messages | 100.0% (95% Wilson interval 97.1%-100.0%) | not reported |
| Macro-F1 over the five labels | 100.0% | not reported |
| Extraction exact match, `customer_name` | 100.0% of 130; 36 of 36 where a name is expected | not reported |
| Extraction exact match, `requested_date` | 98.5% of 130; 32 of 32 where a date is expected | not reported |
| Extraction exact match, `service` | 99.2% of 130; 70 of 71 where a service is expected | not reported |
| Cost per 1,000 messages | 0.39 USD | not applicable |
| Latency per message, p50 / p95 (n=130) | 3.36 s / 4.80 s | not reported |

How to read it:
- **Failure cases, as the union of both runs.** All ten failure codes were captured. Cases 1 to 6 and 10 (invalid JSON, missing or invalid field, empty text twice, text too long, duplicate) were captured in both runs. Cases 7 to 9 (model timeout, model unavailable, bad model output) were captured in the mock run only. That makes 10 of 10 distinct cases, not 17.
- **Lost messages.** The two counts differ because the live run did not send cases 7 to 9, and neither run counts case 1, which is invalid JSON with no message id; n8n rejects it with a 422 before the workflow.
- **Accuracy.** The bootstrap interval for macro-F1 in `metrics.json` is 100%-100%, because resampling a set with no errors cannot produce one. It says nothing about uncertainty; the Wilson interval does.
- **Extraction.** The two date errors are dates filled in where the label says there is none. The service error is one message where a service was expected.
- **Cost** is computed from the `usage` block the API returned for each call, at 0.10 USD per million input tokens and 0.50 USD per million output tokens, the price for prompts of up to 100,000 tokens (Anthropic's pricing page, checked on 2026-12-06; `eval/prices.json`). These prompts are far below that: the largest call of the run had 1,451 input tokens. The whole run spent 0.052 USD of a 3 USD limit, including one check message sent before the first case.
- **Latency** is wall time measured by the harness, one message at a time, on the same machine as n8n, through n8n and the local logging proxy. It includes every model call for the message.

### Development set

The 60 development cases were used while the workflow was built, so they show that it works, not how well it generalizes.

Live, `claude-haiku-5-5` (`measurements/2026-12-06_dev_live_live-haiku-5-5-dev/`, commit `128922e`): 50 of 50 classified correctly (95% Wilson interval 92.9%-100.0%); extraction exact match 100.0% for `customer_name` (9 of 9 where a name is expected), 98.0% for `requested_date` (13 of 13 where a date is expected) and 98.0% for `service` (27 of 27 where a service is expected), each over 50 messages; 0 of 56 messages sent with valid JSON lost, 0 of 10 planted values leaked with 142 model calls checked, 7 of 7 runnable failure cases captured (3 not run), 0.38 USD per 1,000 messages, latency p50 / p95 of 3.33 s / 3.98 s.

Mock model, from a fresh n8n 2.49.9 instance (`measurements/2026-12-05_dev_mock_mock-2-49-9-phones/`). The mock stands in for the model, so this run checks the workflow around it. The same run on 2.18.5, before the upgrade, is in `measurements/2026-12-05_dev_mock_mock-auth/`.

| Check | 2.49.9 | 2.18.5 |
|---|---|---|
| Messages sent with valid JSON that ended nowhere (lost) | 0 of 59 | 0 of 59 |
| Messages in more than one place | 0 | 0 |
| Planted contact and payment values that leaked (tables, responses, model request bodies) | 0 of 10, 164 model calls checked | 0 of 10, 155 model calls checked |
| Failure cases captured as SPEC section 9 says | 10 of 10 (the unavailable-model case as `MODEL_TIMEOUT`, per the decision of 2026-12-05) | 10 of 10 (with the 502 expectation of that version) |
| Classifier answers with no category / two categories | 502 `MODEL_BAD_OUTPUT` / one `complaint` row | same |
| Model error that n8n does not retry (400 on every call) | 502 `MODEL_UNAVAILABLE`, one error row | not run |
| Request without the webhook token | 403, no row | same |
| Double approval, sequential and simultaneous | one outbox row and a 409 | same |
| Contract violations in responses | 0 | 0 |

The 60th dev case is invalid JSON, rejected by n8n before the workflow. On 2.49.9 the timeout case and the unavailable-model case both answered n8n's own 500 after 60 s, and the sweeper logged each as `MODEL_TIMEOUT` 83 s after it started (markers count as stale after 75 s; the sweep runs every 15 s). The mock's classification and extraction scores are in `metrics.json` but are not meaningful, because they measure its keyword rules.

### Caveats

- **The data is synthetic, and the same side wrote it.** The messages and their labels were written for this project by a separate Claude session that was given only [`data/LABELING_GUIDE.md`](data/LABELING_GUIDE.md), on the same side that built the system. They are not customer messages. The classifier's category descriptions restate that guide, boundary cases included, so the held-out set measures agreement with the guide on messages written to follow it. "Blind" here means the held-out file was sealed before any workflow existed, the run was made once, and nothing was tuned on its results.
- **100% on a synthetic set mostly says that the five categories, as the guide defines them, are easy to tell apart.** It does not show how the workflow does on real mail, with typos, forwarded threads, messages that fit two categories or writing the guide did not foresee.
- **n=130.** The Wilson interval still allows an error rate of about 3% on messages like these. Haiku ran once on this set; how much its answers vary between runs was not measured.
- **Masking is a set of regular expressions.** Zero leaks means the 28 planted values were caught in the formats they were written in. A phone number in a format the patterns do not cover would reach the model, and names are not masked by design (see "What the masking protects, and what it does not").
- **Failure cases 7 to 9 were tested only against the mock.** The mock imitates a timeout, a 529 and a non-JSON answer; the real API was not seen doing any of them.
- **Sonnet was not run.** SPEC section 11.5 planned a blind holdout run of `claude-sonnet-5-5` beside Haiku. It was dropped: Haiku made no classification error on the held-out set, so there was no classification error left for Sonnet to fix, and this project calls the paid API only when there is no alternative. Whether Sonnet would do as well, better on the three extraction errors, or worse, was not measured. There is no comparison between models here.
- **Drafts were not graded.** The reply drafts only pass the code rules (no price off the list, no confirmed booking, no compensation). Nobody scored whether they are good replies.
- **No load test.** Messages were sent one at a time, apart from the double approval.

## Differences from SPEC version 1

SPEC.md is now version 1.1, and its §13 lists the changes to the design. The last two items below are about how the plan was carried out and are not in §13.

- **Setup workflow and an `inflight` table.** A new instance has no data tables, so `setup.json` creates them. The `inflight` table is the write-ahead marker that lets the error workflow and the sweeper name the message of an execution that died.
- **Timeout sweeper.** Added because the Error Workflow does not run on a workflow timeout (2.18.5 and 2.49.9; see Errors).
- **Guardrails stays on "stop workflow"**, not "continue (using error output)". In 2.18.5 the Sanitize operation drops failed items instead of routing them to the error output (`Guardrails/actions/execute.js`), which would lose the message. Stopping hands it to the error workflow instead.
- **Basic LLM Chain** writes the draft paragraph; SPEC section 1 did not list it.
- **`PHONE_LOCAL`** custom pattern, for 7-digit numbers that the built-in phone pattern misses.
- **Token counts** are stored as null for now. Whether the Text Classifier and Information Extractor expose usage to later nodes has not been checked (SPEC section 12); cost comes from the `usage` blocks in the proxy log (`model_calls.jsonl`).
- **No Sonnet run.** SPEC section 11.5 planned a blind holdout run of `claude-sonnet-5-5` beside Haiku. It was dropped; the reason is under Caveats.
- **The holdout mock run is at a later commit than the blind run** (`645a59e`, not `ed9ae8f`). SPEC section 11.5 asks for the same commit. The only commit between them adds the blind run's measurement folder; `workflows/` and `eval/` are identical, and both `run.json` files record the same workflow hashes.
- The mock file is `eval/mock_llm.py` (SPEC section 11.2 calls it `mock_model.py`).
- **Who wrote the dataset.** SPEC section 10.1 says the dataset is written by someone who has only the guide. It was: a separate Claude session given only the guide wrote it, but that session is on the same side as the builder, not an outside person.
- **CI runs the unit tests, not the workflows.** SPEC sections 1 and 11.6 describe a GitHub Actions job on the `n8nio/n8n:2.49.9` image that runs the harness against the mock. This repository has no such job, and the image has not been pulled (SPEC section 12). [`.github/workflows/tests.yml`](.github/workflows/tests.yml) runs the unit tests and the leak scan on Ubuntu and Windows with Python 3.10 and 3.12; it never starts n8n. Every harness run here was made by hand on Windows.

## How this was built

I built this with Claude Code. My review agents check each change first, then I review it myself.

## License

MIT for the code in this repository. The exported workflow JSON runs on n8n, which is under the n8n Sustainable Use License; whether publishing these exports in a public repository needs anything further has not been confirmed with n8n yet.
