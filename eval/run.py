"""Harness: sends a labeled split to the workflow and measures it (SPEC section 11).

    python eval/run.py --split dev --mode mock --label <name> [--base-url http://127.0.0.1:5680]
                       [--mock-url http://127.0.0.1:8099]
    python eval/run.py --split dev --mode live --model <id> --max-usd <USD> --label <name>
                       [--proxy-url http://127.0.0.1:8098] [--external-proxy]
    python eval/run.py --validate data/dev.jsonl

Standard library only. The harness talks to n8n, the mock and the proxy on 127.0.0.1 and
nowhere else; in live mode only the proxy (eval/proxy.py) talks to api.anthropic.com. The
harness does not need the API key: n8n sends it from its encrypted credential, and it passes
through the proxy (in this process unless --external-proxy) as a header that is never written.
Exit codes: 0 ok; 1 a gate failed (SPEC 11.4), including a run stopped by --max-usd; 2 usage
error, seal mismatch, a service that does not answer, or a live run refused before it started.

Live mode (SPEC 11.2, 11.5):
  - --model and --max-usd are required, and the model needs a complete entry in
    eval/prices.json (both prices, source URL and date). Otherwise the run does not start.
  - The proxy is started inside this process on --proxy-url, or an already running one is used
    with --external-proxy. It refuses calls past the limit by itself; the harness also stops
    sending once the money spent reaches --max-usd. Calls in flight still finish, so the
    overshoot is at most one message. A stopped run is written with "complete": false.
  - Before the first dataset case, one synthetic message checks that the proxy logs the model
    calls (else n8n's credential does not point to it) and that n8n asks for --model.
  - Failure cases 7-9 (model faults) and the model probes need the mock: they are not sent and
    are reported as not run.
  - The first holdout run per model and mode is blind and needs workflows/ and eval/ committed;
    later ones are post-fix (detected from measurements/*/run.json). A blind run that stops
    early stays the blind run. On holdout the terminal shows only a case counter.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metrics as M  # noqa: E402
import proxy as P  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
MEASUREMENTS = ROOT / "measurements"
DATA = ROOT / "data"
SPLIT_FILES = {"dev": DATA / "dev.jsonl", "holdout": DATA / "holdout.jsonl"}
SEAL_FILE = DATA / "HOLDOUT.sha256"
WORKFLOW_DIR = ROOT / "workflows"
INJECT_MODES = {"model_timeout": "timeout", "model_unavailable": "unavailable", "model_bad_output": "bad_output"}
REQUEST_TIMEOUT = 120  # seconds per request (SPEC 9)
SETTLE_TIMEOUT = 120  # seconds to wait for the sweeper after the last case
# Answers a real model can give, sent after the dataset cases (not dataset rows). "rejected" is a 400
# that n8n does not retry: since 2.49.9 it is the only way left to reach the 502 MODEL_UNAVAILABLE
# branch, because a 529 is retried past the 60 s timeout (SPEC 9).
PROBES = (("no_category", "MODEL_BAD_OUTPUT"), ("two_categories", "complaint"), ("rejected", "MODEL_UNAVAILABLE"))
# Where the in-process proxy forwards. Always the real API; tests replace it with the mock on
# 127.0.0.1 (proxy.check_upstream allows nothing else). Deliberately not a command-line option.
PROXY_UPSTREAM = P.ANTHROPIC
TOKEN_HEADER = "X-Inbox-Token"  # the webhooks' Header Auth credential (scripts/mock_credential.py)
DEFAULT_TOKEN_FILE = ROOT / ".n8n-data" / "webhook-token.txt"  # git-ignored
N8N_HEADERS = {}  # filled in run(); sent to n8n only, never to the mock, never written to measurements/
RESERVED_EMAIL = (".example.com", ".example.org", ".example.net", ".test", ".example")
GUIDE_QUOTAS = {
    "dev": {"rows": 60, "classify": 50, "failure": 10, "pii_rows": 8},
    "holdout": {"rows": 140, "classify": 130, "failure": 10, "pii_rows": 20},
}
FAILURE_CODES = ("INVALID_JSON", "MISSING_FIELD", "INVALID_FIELD", "EMPTY_TEXT", "TEXT_TOO_LONG",
                 "MODEL_TIMEOUT", "MODEL_UNAVAILABLE", "MODEL_BAD_OUTPUT", "DUPLICATE")


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def sha256_file(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def check_seal(path=None, seal=None):
    """True if the holdout matches the hash recorded in data/HOLDOUT.sha256."""
    path = pathlib.Path(path or SPLIT_FILES["holdout"])
    seal = pathlib.Path(seal or SEAL_FILE)
    expected = seal.read_text(encoding="ascii").split()[0].strip().lower()
    return sha256_file(path) == expected


def load_rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


# --------------------------------------------------------------------------
# --validate (no network; prints counts and problems, never row contents)
# --------------------------------------------------------------------------

def validate_rows(rows, split):
    """Checks rows against LABELING_GUIDE.md sections 2, 3 and 8. Returns a list of problems."""
    problems = []
    prefix = "dev" if split == "dev" else "hold"
    seen = set()
    for i, row in enumerate(rows, 1):
        where = "line %d" % i
        expected_id = "%s-%03d" % (prefix, i)
        if row.get("id") != expected_id:
            problems.append("%s: id is not %s" % (where, expected_id))
        if row.get("id") in seen:
            problems.append("%s: duplicate id" % where)
        seen.add(row.get("id"))
        if row.get("split") != split:
            problems.append("%s: split is not %s" % (where, split))
        if row.get("lang") not in ("es", "en", "mixed"):
            problems.append("%s: lang" % where)
        exp = row.get("expected") or {}
        kind = exp.get("kind")
        if kind not in ("classify", "failure"):
            problems.append("%s: expected.kind" % where)
            continue
        if set((exp.get("fields") or {}).keys()) != set(M.FIELDS):
            problems.append("%s: expected.fields keys" % where)
        req = row.get("request")
        if row.get("raw_body") is None:
            if not isinstance(req, dict):
                problems.append("%s: request missing" % where)
                continue
            if req.get("message_id") != "m-" + str(row.get("id")):
                problems.append("%s: message_id is not m-<id>" % where)
        if kind == "classify":
            if exp.get("label") not in M.LABELS:
                problems.append("%s: label" % where)
            if exp.get("failure_code") is not None:
                problems.append("%s: failure_code must be null" % where)
            text = req.get("text") if isinstance(req, dict) else None
            if not isinstance(text, str) or not text.strip():
                problems.append("%s: text" % where)
                continue
            if exp["label"] == "spam" and any(exp["fields"].get(f) is not None for f in M.FIELDS):
                problems.append("%s: spam fields must be null" % where)
            for item in exp.get("pii") or []:
                if item.get("type") not in ("email", "phone", "card"):
                    problems.append("%s: pii type" % where)
                if item.get("value") not in text:
                    problems.append("%s: pii value is not a substring of the text" % where)
                if item.get("type") == "email":
                    domain = "." + item["value"].rsplit("@", 1)[-1].lower()
                    if not domain.endswith(RESERVED_EMAIL):
                        problems.append("%s: email outside the reserved domains" % where)
        else:
            if exp.get("failure_code") not in FAILURE_CODES:
                problems.append("%s: failure_code" % where)
            if exp.get("pii"):
                problems.append("%s: failure rows have no pii" % where)
    quota = GUIDE_QUOTAS.get(split)
    if quota:
        kinds = [r.get("expected", {}).get("kind") for r in rows]
        counts = {"rows": len(rows), "classify": kinds.count("classify"), "failure": kinds.count("failure"),
                  "pii_rows": sum(1 for r in rows if r.get("expected", {}).get("pii"))}
        for key, want in quota.items():
            if counts[key] != want:
                problems.append("quota: %s is %d, the guide says %d" % (key, counts[key], want))
        codes = [r["expected"].get("failure_code") for r in rows if r.get("expected", {}).get("kind") == "failure"]
        if sorted(set(codes)) != sorted(FAILURE_CODES):
            problems.append("quota: failure codes do not cover the nine codes")
    return problems


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def http(method, url, body=None, raw=None, headers=None, timeout=REQUEST_TIMEOUT):
    """(status, parsed body or text, seconds). Status 0 means no answer."""
    data = raw.encode("utf-8") if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, payload = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, payload = exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        return 0, {"_transport_error": type(exc).__name__}, time.perf_counter() - t0
    elapsed = time.perf_counter() - t0
    text = payload.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text) if text else None
    except ValueError:
        parsed = text
    return status, parsed, elapsed


def hook(method, url, **kwargs):
    """http() towards n8n, with the webhook token."""
    kwargs["headers"] = {**N8N_HEADERS, **(kwargs.get("headers") or {})}
    return http(method, url, **kwargs)


def read_token(path):
    token = os.environ.get("INBOX_TRIAGE_TOKEN")
    if token:
        return token.strip()
    try:
        return pathlib.Path(path).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def wait_for(fn, seconds, every=2.0):
    deadline = time.monotonic() + seconds
    while True:
        result = fn()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(every)


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------

def git_commit():
    """HEAD and whether workflows/ or eval/ have uncommitted changes. If git fails (not installed,
    not a repository, any exit code other than 0), both are None, and the blind gate treats None
    as dirty: an unknown state is never taken for a clean one."""
    unknown = {"commit": None, "workflows_or_eval_dirty": None}
    try:
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
        dirty = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--", "workflows", "eval"],
                               capture_output=True, text=True)
    except OSError:
        return unknown
    if head.returncode != 0 or dirty.returncode != 0 or not head.stdout.strip():
        return unknown
    return {"commit": head.stdout.strip(), "workflows_or_eval_dirty": bool(dirty.stdout.strip())}


def group_rows(export):
    by_mid = {}
    for table in ("inbox_triage", "inbox_errors", "alerts", "outbox"):
        for row in export.get(table, []):
            by_mid.setdefault(row.get("message_id"), {}).setdefault(table, []).append(row)
    return by_mid


def live_precheck(args, prices):
    """Reasons a live run must not start (nothing has been sent yet)."""
    problems = []
    if not P.valid_limit(args.max_usd):
        problems.append("--max-usd is required in live mode (a finite amount in USD, above 0)")
    if not args.model:
        problems.append("--model is required in live mode (the model id the workflow asks for)")
    elif P.price_for(args.model, prices) is None:
        problems.append("eval/prices.json has no complete price for %s (input and output price, source URL and "
                        "date checked) [confirmar]: without it the spending limit cannot be enforced" % args.model)
    return problems


def prior_blind_runs(split, mode, model_key, root=None):
    """Folders in measurements/ that already hold the blind run for this split, mode and model."""
    found = []
    for meta_path in sorted(pathlib.Path(root or MEASUREMENTS).glob("*/run.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (meta.get("split") == split and meta.get("mode") == mode and meta.get("blind") is True
                and meta.get("model_key") == model_key):
            found.append(meta_path.parent.name)
    return found


def run_cost(calls, prices):
    """Spending of the logged calls, priced with eval/prices.json (SPEC 11.3)."""
    by_n, spent, unpriced, cache, unreadable = {}, 0.0, 0, 0, 0
    for call in calls:
        usage = call.get("usage")
        if call.get("status") == 200 and not usage:
            unreadable += 1
        if not usage:
            continue
        entry = P.price_for(call.get("response_model"), prices) or P.price_for(call.get("model"), prices)
        cost = P.cost_usd(usage, entry)
        if cost is None:
            unpriced += 1
            continue
        cache += int(usage.get("cache_creation_input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0)
        by_n[call.get("n")] = cost
        spent += cost
    return {"spent_usd": spent, "by_n": by_n, "unpriced_calls": unpriced, "cache_tokens": cache,
            "unreadable_usage": unreadable}


def preflight_problem(status, calls, model):
    """Checks the synthetic message sent before the first dataset case in live mode."""
    if not calls:
        return ("the proxy logged no model call: the n8n credential's Base URL does not point to the proxy "
                "(import it with scripts/live_credential.py)")
    asked = sorted({c.get("model") for c in calls if c.get("model") != model})
    if asked:
        return ("the workflow asks for %s, but --model is %s; the model is set in workflows/inbox-triage.json "
                "(node Claude)" % (", ".join(map(str, asked)), model))
    refused = [c.get("refused") for c in calls if c.get("refused")]
    if refused:
        return "the proxy refused the call: %s" % refused[0]
    if status != 200:
        return "the preflight message answered %s instead of 200" % status
    return None


def message_costs(cases, by_n):
    """Cost of each classifiable message: the calls logged while its case ran."""
    costs = []
    for case in cases:
        span = case.get("calls")
        if case["kind"] != "classify" or not span or not case["sends"]:
            continue
        costs.append(sum(by_n.get(n, 0.0) for n in range(span[0], span[1])))
    return costs


def run(args):
    split_file = SPLIT_FILES[args.split]
    if args.split == "holdout" and not check_seal():
        print("seal mismatch: data/holdout.jsonl does not match data/HOLDOUT.sha256", file=sys.stderr)
        return 2
    live = args.mode == "live"
    prices = P.load_prices(args.prices) if live else {}
    if live:
        problems = live_precheck(args, prices)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 2
    model_key = args.model if live else "mock"
    blind = None
    if args.split == "holdout":
        blind = not prior_blind_runs("holdout", args.mode, model_key)
        if blind and git_commit()["workflows_or_eval_dirty"] is not False:
            print("a blind run needs workflows/ and eval/ committed (SPEC 11.5)", file=sys.stderr)
            return 2
    token = read_token(args.token_file)
    if not token:
        print("no webhook token: set INBOX_TRIAGE_TOKEN or create %s with scripts/mock_credential.py"
              % args.token_file, file=sys.stderr)
        return 2
    N8N_HEADERS[TOKEN_HEADER] = token

    proxy_server = None
    if live:
        calls_base = args.proxy_url.rstrip("/")
        if args.external_proxy:
            status, health, _ = http("GET", calls_base + "/_control/health", timeout=5)
            if status != 200 or not isinstance(health, dict) or health.get("upstream") != P.ANTHROPIC:
                print("no proxy to %s answers at %s (start eval/proxy.py)" % (P.ANTHROPIC, calls_base), file=sys.stderr)
                return 2
        else:
            parsed = urllib.parse.urlparse(calls_base)
            try:
                proxy_server = P.make_server(args.max_usd, prices, host=parsed.hostname, port=parsed.port,
                                             upstream=PROXY_UPSTREAM)
            except OSError as exc:
                print("cannot start the proxy on %s (%s); stop the other one or use --external-proxy"
                      % (calls_base, type(exc).__name__), file=sys.stderr)
                return 2
            threading.Thread(target=proxy_server.serve_forever, daemon=True).start()
    else:
        calls_base = args.mock_url.rstrip("/")
        if http("GET", calls_base + "/_control/health", timeout=5)[0] != 200:
            print("the mock model does not answer at %s (start eval/mock_llm.py)" % calls_base, file=sys.stderr)
            return 2
        http("POST", calls_base + "/_control/reset", body={})
    try:
        return run_cases(args, split_file, calls_base, live, prices, model_key, blind)
    finally:
        if proxy_server:
            proxy_server.shutdown()
            proxy_server.server_close()


def run_cases(args, split_file, calls_base, live, prices, model_key, blind):
    base = args.base_url.rstrip("/")
    mock = args.mock_url.rstrip("/")
    webhook = base + "/webhook/inbox-triage"
    quiet = args.split == "holdout"  # no per-case results on the terminal before the folder is committed

    def next_call():
        return http("GET", calls_base + "/_control/calls?since=999999999")[1].get("next", 0)

    def calls_since(n):
        return http("GET", calls_base + "/_control/calls?since=%d" % n)[1].get("calls", [])

    # Activation lags /healthz by a few seconds: retry until the webhooks are registered.
    setup = wait_for(lambda: hook("POST", webhook + "/setup", body={}, timeout=30)[0] == 200, args.activation_wait)
    if not setup:
        print("the workflows did not answer within %d s (are they imported and published?)" % args.activation_wait,
              file=sys.stderr)
        return 2

    rows = load_rows(split_file)
    started = dt.datetime.now(dt.timezone.utc)
    run_id = "r" + started.strftime("%Y%m%dT%H%M%SZ")
    call_start = next_call()
    extra_accepted = []

    if live:
        pre_mid = run_id + "-live-preflight"
        status, _, _ = hook("POST", webhook, body={"message_id": pre_mid, "channel": "email",
                                                    "received_at": "2026-12-08T10:00:00-06:00",
                                                    "text": "Hola, quiero cita el jueves"})
        problem = preflight_problem(status, calls_since(call_start), args.model)
        if problem:
            print("live run refused before the first case: " + problem, file=sys.stderr)
            return 2
        extra_accepted.append(pre_mid)

    out_dir = None
    if blind is not None:  # holdout: mark the folder before any case is sent
        out_dir = new_out_dir(args, run_id, started)
        write_stub(out_dir, args, run_id, started, {"model_key": model_key, "blind": blind, "post_fix": not blind})

    print("run %s: %d cases from %s%s" % (run_id, len(rows), split_file.name,
                                         "" if blind is None else (" (blind)" if blind else " (post-fix)")), flush=True)

    # A request without the token must be refused before the workflow runs (SPEC 3.1, security review).
    probe_mid = run_id + "-no-token-probe"
    probe_status = http("POST", webhook, body={"message_id": probe_mid, "channel": "email",
                                               "received_at": "2026-12-08T10:00:00-06:00", "text": "hola"})[0]

    cases = []
    stopped = None
    for index, row in enumerate(rows, 1):
        exp = row["expected"]
        inject = row.get("inject")
        if live:
            spent = run_cost(calls_since(call_start), prices)["spent_usd"]
            health = http("GET", calls_base + "/_control/health", timeout=5)[1]
            if spent >= args.max_usd:
                stopped = "spending limit: %.4f of %.4f USD spent" % (spent, args.max_usd)
            elif isinstance(health, dict) and health.get("blocked"):
                stopped = "the proxy stopped forwarding: %s" % health["blocked"]
            elif isinstance(health, dict) and (health.get("spent_usd") or 0) >= (health.get("max_usd") or 0):
                # an external proxy with a lower limit than --max-usd, or a proxy that does not answer
                stopped = "the proxy's own limit: %s of %s USD spent" % (health.get("spent_usd"), health.get("max_usd"))
            elif not isinstance(health, dict):
                stopped = "the proxy does not answer"
            if stopped:
                break
            if inject:  # model faults cannot be produced with the real API (SPEC 9)
                cases.append({"case_id": row["id"], "kind": exp["kind"], "message_id": None, "sends": [],
                              "not_run": "model fault: runs only against the mock"})
                continue
        rid = "%s/%s" % (run_id, row["id"])
        sent_mid = None
        sends = []
        first_call = next_call() if live else None
        if inject:
            http("POST", mock + "/_control/fault", body={"mode": INJECT_MODES[inject]})
        try:
            for _ in range(int(row.get("send_times") or 1)):
                if row.get("raw_body") is not None:
                    status, body, secs = hook("POST", webhook, raw=row["raw_body"], headers={"X-Request-Id": rid})
                    request_record = {"raw_body": row["raw_body"]}
                else:
                    req = dict(row["request"])
                    if isinstance(req.get("message_id"), str):
                        req["message_id"] = "%s-%s" % (run_id, req["message_id"])
                        sent_mid = req["message_id"]
                    status, body, secs = hook("POST", webhook, body=req, headers={"X-Request-Id": rid})
                    request_record = req
                sends.append({"request": request_record, "status": status, "body": M.strip_stacktrace(body),
                              "latency_s": round(secs, 4)})
        finally:
            if inject:
                http("POST", mock + "/_control/reset", body={})
        case = {"case_id": row["id"], "kind": exp["kind"], "message_id": sent_mid, "sends": sends}
        if live:
            case["calls"] = [first_call, next_call()]
        cases.append(case)
        last = sends[-1]
        if quiet:
            print("  case %d of %d" % (index, len(rows)), flush=True)
        else:
            print("  %s %s -> %s %s" % (row["id"], exp.get("failure_code") or exp.get("label"), last["status"],
                                        (last["body"] or {}).get("label") or (last["body"] or {}).get("error_code")
                                        if isinstance(last["body"], dict) else ""), flush=True)
    if stopped:
        print("stopped before case %d of %d: %s" % (len(cases) + 1, len(rows), stopped), flush=True)
    rows_run = rows[:len(cases)]

    # Classifier answers a real model can give: no category at all, or two. Not dataset cases.
    # They need the mock's fault modes, so live runs skip them.
    probes = {}
    for mode, expect in (() if live else PROBES):
        mid = "%s-probe-%s" % (run_id, mode.replace("_", "-"))
        http("POST", mock + "/_control/fault", body={"mode": mode})
        try:
            status, body, _ = hook("POST", webhook, body={"message_id": mid, "channel": "email",
                                                           "received_at": "2026-12-08T10:00:00-06:00",
                                                           "text": "Hola, quiero cita el jueves"})
        finally:
            http("POST", mock + "/_control/reset", body={})
        probes[mode] = {"message_id": mid, "expect": expect, "status": status, "body": M.strip_stacktrace(body)}

    accepted = ([c["message_id"] for c in cases if c["message_id"]] + [p["message_id"] for p in probes.values()]
                + extra_accepted)

    def export_rows():
        status, body, _ = hook("GET", webhook + "/export?prefix=" + run_id, timeout=60)
        return body if status == 200 and isinstance(body, dict) else None

    def settled():
        export = export_rows()
        if export is None:
            return None
        lost, _ = M.lost_and_duplicated(accepted, group_rows(export))
        return export if not lost else None

    export = wait_for(settled, SETTLE_TIMEOUT, every=5) or export_rows() or {}
    outbox_before = len(export.get("outbox", []))

    approval = check_approvals(base, run_id, export)
    approval["no_token_status"] = probe_status
    approval["no_token_rows"] = len(group_rows(export_rows() or {}).get(probe_mid, {}).get("inbox_triage", []))
    export_final = export_rows() or export
    ended = dt.datetime.now(dt.timezone.utc)
    calls = calls_since(call_start)

    result = compute(rows_run, cases, export, export_final, calls, args.mode, outbox_before, approval)
    if live:
        result["classifier_probes"] = {"ok": None, "not_run": "the model probes need the mock's fault modes"}
        spend = run_cost(calls, prices)
        costs = message_costs(cases, spend["by_n"])
        mean = sum(costs) / len(costs) if costs else None
        result["cost"] = {
            "computed": True, "model": args.model, "price": P.price_for(args.model, prices),
            "spent_usd": round(spend["spent_usd"], 6), "messages_priced": len(costs),
            "mean_per_message_usd": mean, "per_1000_messages_usd": None if mean is None else mean * 1000,
            "unpriced_calls": spend["unpriced_calls"], "unreadable_usage": spend["unreadable_usage"],
            "cache_tokens": spend["cache_tokens"],
            "note": "spent_usd includes the preflight message; the per-message cost covers classifiable cases",
        }
        result["budget"] = {"max_usd": args.max_usd, "spent_usd": round(spend["spent_usd"], 6),
                            "stopped": stopped, "cases_sent": len(cases), "cases_total": len(rows)}
        if stopped:
            result["gates_failed"].append("run stopped before the end (%s); %d of %d cases not sent"
                                          % (stopped, len(rows) - len(cases), len(rows)))
        if spend["unpriced_calls"] or spend["unreadable_usage"]:
            result["gates_failed"].append("cost incomplete: %d calls without a price, %d without usage"
                                          % (spend["unpriced_calls"], spend["unreadable_usage"]))
    else:
        result["classifier_probes"] = check_probes(probes, group_rows(export_final))
        if not result["classifier_probes"]["ok"]:
            result["gates_failed"].append("model probes failed (no category, two categories, rejected)")
    meta = {"model_key": model_key, "blind": blind, "post_fix": None if blind is None else not blind,
            "complete": not stopped, "max_usd": args.max_usd if live else None}
    out_dir = write_outputs(args, run_id, started, ended, rows_run, cases, export_final, calls, result, approval, meta,
                            out_dir)
    print_summary(result, out_dir, quiet=args.split == "holdout")
    return 1 if result["gates_failed"] else 0


def check_probes(probes, by_mid):
    """no_category must end as one MODEL_BAD_OUTPUT error (502), rejected as one MODEL_UNAVAILABLE
    error (502), two_categories as one complaint row."""
    out = {}
    for mode, probe in probes.items():
        rows = by_mid.get(probe["message_id"], {})
        triage, errors = rows.get("inbox_triage", []), rows.get("inbox_errors", [])
        body = probe["body"] if isinstance(probe["body"], dict) else {}
        if probe["expect"].startswith("MODEL_"):
            code = probe["expect"]
            ok = (probe["status"] == 502 and body.get("error_code") == code and not triage
                  and len(errors) == 1 and errors[0].get("error_code") == code)
        else:
            ok = (probe["status"] == 200 and body.get("label") == probe["expect"] and len(triage) == 1
                  and triage[0].get("label") == probe["expect"] and not errors)
        out[mode] = {"status": probe["status"], "response": body, "triage_rows": len(triage),
                     "error_rows": len(errors), "ok": ok}
    out["ok"] = all(v["ok"] for v in out.values())
    return out


def check_approvals(base, run_id, export):
    """SPEC 8 invariants: double approval gives one outbox row and one 409, also when the two calls
    arrive at the same time; spam and unknown ids are refused."""
    url = base + "/webhook/inbox-triage/approve"
    triage = export.get("inbox_triage", [])
    pending = [r for r in triage if r.get("reply_status") == "pending_approval"]
    spam = [r for r in triage if r.get("label") == "spam"]
    out = {"checked": bool(pending)}
    if not pending:
        return out
    target = pending[0]["message_id"]
    body = {"message_id": target, "decision": "approve", "approver": "harness"}
    out["first_status"] = hook("POST", url, body=body)[0]
    out["second_status"] = hook("POST", url, body=body)[0]
    if spam:
        out["spam_status"] = hook("POST", url, body={**body, "message_id": spam[0]["message_id"]})[0]
    out["unknown_status"] = hook("POST", url, body={**body, "message_id": run_id + "-does-not-exist"})[0]
    out["target"] = target
    if len(pending) > 1:
        concurrent = pending[1]["message_id"]
        start = threading.Barrier(2)
        statuses = []

        def approve():
            start.wait()
            statuses.append(hook("POST", url, body={**body, "message_id": concurrent})[0])

        workers = [threading.Thread(target=approve) for _ in range(2)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        out["concurrent_target"] = concurrent
        out["concurrent_statuses"] = sorted(statuses)
    return out


def compute(rows, cases, export, export_final, calls, mode, outbox_before, approval):
    by_mid = group_rows(export_final)
    by_case = {c["case_id"]: c for c in cases}
    gold, pred, pairs, latencies, contract = [], [], [], [], []
    for row in rows:
        case = by_case[row["id"]]
        for send in case["sends"]:
            text = (row.get("request") or {}).get("text") if isinstance(row.get("request"), dict) else None
            for problem in M.contract_violations(send["status"], send["body"], text if isinstance(text, str) else None):
                contract.append({"case_id": row["id"], "problem": problem})
        if row["expected"]["kind"] != "classify":
            continue
        send = case["sends"][-1]
        body = send["body"] if isinstance(send["body"], dict) else {}
        ok = send["status"] == 200 and body.get("status") == "triaged"
        gold.append(row["expected"]["label"])
        pred.append(body.get("label") if ok else M.ERROR_COLUMN)
        pairs.append((row["expected"]["fields"], body.get("fields") if ok else None))
        latencies.append(send["latency_s"])

    hits = sum(1 for g, p in zip(gold, pred) if g == p)
    lo, hi = M.wilson(hits, len(gold))
    blo, bhi = M.bootstrap_macro_f1(gold, pred)
    columns, matrix = M.confusion(gold, pred)

    pii_cases = [{"case_id": r["id"], "message_id": by_case[r["id"]]["message_id"], "pii": r["expected"]["pii"]}
                 for r in rows if r["expected"].get("pii")]
    responses = {c["case_id"]: [json.dumps(s["body"], ensure_ascii=False) for s in c["sends"]] for c in cases}
    call_texts = [json.dumps(c.get("body"), ensure_ascii=False) for c in calls]
    pii = M.pii_report(pii_cases, by_mid, responses, call_texts)
    pii["model_calls_checked"] = len(calls)
    pii["surface_gaps"] = M.surface_gaps(mode, calls, len(gold))

    failures = {}
    for row in rows:
        if row["expected"]["kind"] != "failure":
            continue
        case = by_case[row["id"]]
        code = row["expected"]["failure_code"]
        rows_for = by_mid.get(case["message_id"], {}) if case["message_id"] else {}
        status, reason = M.failure_captured(code, case["sends"], rows_for, mode)
        failures[row["id"]] = {"code": code, "result": status, "reason": reason}
    runnable = [f for f in failures.values() if f["result"] != "not_run"]
    captured = [f for f in runnable if f["result"] == "captured"]

    accepted = [c["message_id"] for c in cases if c["message_id"]]
    lost, duplicated = M.lost_and_duplicated(accepted, by_mid)

    drafts = [r for r in export_final.get("inbox_triage", []) if r.get("draft_reply")]
    invented = [{"message_id": r["message_id"], "amounts": M.invented_prices(r["draft_reply"])}
                for r in drafts if M.invented_prices(r["draft_reply"])]
    outbox = export_final.get("outbox", [])
    approved_ids = {approval.get("target")} if approval.get("first_status") == 200 else set()
    if 200 in approval.get("concurrent_statuses", []):
        approved_ids.add(approval.get("concurrent_target"))
    unapproved_outbox = [r for r in outbox if r.get("message_id") not in approved_ids]
    approval_ok = (not approval.get("checked")) or (
        approval.get("first_status") == 200 and approval.get("second_status") == 409
        and approval.get("unknown_status") == 404 and approval.get("spam_status", 409) == 409
        and sum(1 for r in outbox if r.get("message_id") == approval.get("target")) == 1
        and ("concurrent_target" not in approval or (
            approval["concurrent_statuses"] == [200, 409]
            and sum(1 for r in outbox if r.get("message_id") == approval["concurrent_target"]) == 1)))
    token_ok = approval.get("no_token_status") in (401, 403) and approval.get("no_token_rows", 0) == 0

    gates = []
    if lost:
        gates.append("lost messages: %d" % len(lost))
    if pii["pii_values_leaked"]:
        gates.append("personal data leaked: %d values" % pii["pii_values_leaked"])
    gates += pii["surface_gaps"]
    if len(captured) != len(runnable):
        gates.append("failure cases not captured: %d" % (len(runnable) - len(captured)))
    if unapproved_outbox or outbox_before:
        gates.append("outbox rows without approval: %d" % (len(unapproved_outbox) + outbox_before))
    if not approval_ok:
        gates.append("approval invariants failed")
    if not token_ok:
        gates.append("a request without the webhook token was not refused (status %s)" % approval.get("no_token_status"))
    if contract:
        gates.append("contract violations: %d" % len(contract))

    meaningful = mode != "mock"
    return {
        "classification": {
            "meaningful": meaningful, "n": len(gold), "accuracy": hits / len(gold) if gold else None,
            "accuracy_wilson95": [lo, hi], "macro_f1": M.macro_f1(gold, pred) if gold else None,
            "macro_f1_bootstrap95": [blo, bhi], "per_label": M.per_label(gold, pred),
            "confusion_columns": columns, "confusion": matrix,
        },
        "extraction": {"meaningful": meaningful, "fields": M.extraction_scores(pairs)},
        "pii": pii,
        "failures": {"cases": failures, "captured": len(captured), "runnable": len(runnable),
                     "not_run": len(failures) - len(runnable)},
        "lost": {"sent": len(accepted), "lost": lost, "duplicated": duplicated},
        "latency_s": {"meaningful": meaningful, "n": len(latencies), "p50": M.nearest_rank(latencies, 50),
                      "p95": M.nearest_rank(latencies, 95)},
        "cost": {"computed": False, "reason": "mock mode: tokens are approximate and prices are not loaded"},
        "drafts": {"with_draft": len(drafts), "invented_price": invented,
                   "outbox_before_approvals": outbox_before, "outbox_without_approval": len(unapproved_outbox)},
        "approval": {**approval, "ok": approval_ok},
        "webhook_token": {"no_token_status": approval.get("no_token_status"), "ok": token_ok},
        "contract_violations": contract,
        "gates_failed": gates,
    }


def new_out_dir(args, run_id, started, root=None):
    root = pathlib.Path(root or MEASUREMENTS)
    name = "%s_%s_%s_%s" % (started.strftime("%Y-%m-%d"), args.split, args.mode, args.label)
    out_dir = root / name
    if out_dir.exists():
        out_dir = root / (name + "_" + run_id)
    out_dir.mkdir(parents=True)
    return out_dir


def write_stub(out_dir, args, run_id, started, meta):
    """A holdout run marks its folder before the first case is sent. If the run dies on the way,
    the folder still says that a blind run for this model and mode was started (SPEC 11.5)."""
    stub = {"run_id": run_id, "started": started.isoformat(), "split": args.split, "mode": args.mode,
            "label": args.label, "model_key": meta.get("model_key"), "blind": meta.get("blind"),
            "post_fix": meta.get("post_fix"), "complete": False,
            "note": "written before the first case; the end of the run replaces it"}
    (out_dir / "run.json").write_text(json.dumps(stub, indent=2) + "\n", encoding="utf-8", newline="\n")


def write_outputs(args, run_id, started, ended, rows, cases, export, calls, result, approval, meta=None,
                  out_dir=None):
    out_dir = out_dir or new_out_dir(args, run_id, started)
    models = sorted({r.get("model") for r in export.get("inbox_triage", []) if r.get("model")})
    meta = meta or {}
    live = args.mode == "live"
    run_meta = {
        "run_id": run_id, "started": started.isoformat(), "ended": ended.isoformat(),
        "split": args.split, "mode": args.mode, "label": args.label,
        "git": git_commit(),
        "workflow_sha256": {p.name: sha256_file(p) for p in sorted(WORKFLOW_DIR.glob("*.json"))},
        "dataset_sha256": sha256_file(SPLIT_FILES[args.split]),
        "n8n_version": args.n8n_version,
        "model_ids": models,
        "model_ids_at_the_api": sorted({str(c.get(k)) for c in calls for k in ("model", "response_model")
                                        if c.get(k)}) if live else None,
        "model_note": ("model ids as asked by n8n and as answered by the API, from the proxy log" if live else
                       "mock server (eval/mock_llm.py); the model id is the one configured in the workflow"),
        "model_key": meta.get("model_key"),
        "blind": meta.get("blind"),
        "post_fix": meta.get("post_fix"),
        "complete": meta.get("complete", True),
        "cases_sent": len(cases),
        "max_usd": meta.get("max_usd"),
    }
    dump = lambda path, obj: path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
                                             newline="\n")
    dump(out_dir / "run.json", run_meta)
    with open(out_dir / "cases.jsonl", "w", encoding="utf-8", newline="\n") as fh:
        for case in cases:
            fh.write(json.dumps(case, ensure_ascii=False) + "\n")
    dump(out_dir / "rows.json", export)
    with open(out_dir / "model_calls.jsonl", "w", encoding="utf-8", newline="\n") as fh:
        for call in calls:
            # A fixed list of keys: request body, usage and outcome; never headers (SPEC 11.2).
            fh.write(json.dumps({k: call.get(k) for k in ("n", "ts", "kind", "fault", "model", "body", "usage",
                                                          "status", "response_model", "cost_usd", "refused")
                                 if k in call}, ensure_ascii=False) + "\n")
    dump(out_dir / "metrics.json", result)
    cls = result["classification"]
    lines = ["gold," + ",".join(cls["confusion_columns"])]
    for gold in M.LABELS:
        lines.append(gold + "," + ",".join(str(cls["confusion"][gold][c]) for c in cls["confusion_columns"]))
    (out_dir / "confusion.csv").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    (out_dir / "report.md").write_text(report_md(run_meta, result), encoding="utf-8", newline="\n")
    return out_dir


def pct(x):
    return "n/a" if x is None else "%.1f%%" % (100 * x)


def report_md(meta, r):
    cls, pii, fail, lost = r["classification"], r["pii"], r["failures"], r["lost"]
    note = "" if cls["meaningful"] else " (not meaningful: mock model)"
    kind = "" if meta.get("blind") is None else (" Blind run." if meta["blind"] else " Post-fix run.")
    cut = "" if meta.get("complete", True) else " Stopped early: %d of the split's cases sent." % meta["cases_sent"]
    lines = [
        "# %s run %s" % (meta["split"], meta["run_id"]), "",
        "Mode: %s. Label: %s. Commit: %s.%s%s" % (meta["mode"], meta["label"], meta["git"]["commit"], kind, cut), "",
        "| Check | Result |", "|---|---|",
        "| Lost messages | %d of %d |" % (len(lost["lost"]), lost["sent"]),
        "| Messages in more than one place | %d |" % len(lost["duplicated"]),
        "| PII values leaked | %d of %d planted (tables, responses and %d model calls checked) |"
        % (pii["pii_values_leaked"], pii["pii_values_planted"], pii["model_calls_checked"]),
        "| Failure cases captured | %d / %d runnable, %d not run |" % (fail["captured"], fail["runnable"], fail["not_run"]),
        "| Outbox rows without approval | %d |" % r["drafts"]["outbox_without_approval"],
        "| Approval invariants (sequential and concurrent) | %s |" % ("ok" if r["approval"]["ok"] else "FAILED"),
        "| Request without the webhook token refused | %s (status %s) |" % (
            "ok" if r["webhook_token"]["ok"] else "FAILED", r["webhook_token"]["no_token_status"]),
        "| Contract violations | %d |" % len(r["contract_violations"]),
        "| Accuracy%s | %s (95%% Wilson %s-%s, n=%d) |" % (note, pct(cls["accuracy"]), pct(cls["accuracy_wilson95"][0]),
                                                           pct(cls["accuracy_wilson95"][1]), cls["n"]),
        "| Macro-F1%s | %s |" % (note, pct(cls["macro_f1"])),
        "| Latency p50 / p95%s | %s / %s s (n=%d) |" % (note, r["latency_s"]["p50"], r["latency_s"]["p95"],
                                                         r["latency_s"]["n"]),
    ]
    cost = r.get("cost") or {}
    if cost.get("computed"):
        lines.append("| Cost per 1,000 messages (%s) | %s USD (spent %.4f USD of %s; %d messages priced) |" % (
            cost["model"], "n/a" if cost["per_1000_messages_usd"] is None else "%.4f" % cost["per_1000_messages_usd"],
            cost["spent_usd"], r["budget"]["max_usd"], cost["messages_priced"]))
    lines += ["", "Gates failed: %s" % (", ".join(r["gates_failed"]) or "none"), ""]
    lines += ["## Failure cases", "", "| Case | Code | Result | Reason |", "|---|---|---|---|"]
    for cid, f in fail["cases"].items():
        lines.append("| %s | %s | %s | %s |" % (cid, f["code"], f["result"], f["reason"]))
    return "\n".join(lines) + "\n"


def print_summary(r, out_dir, quiet=False):
    cls, pii, fail, lost = r["classification"], r["pii"], r["failures"], r["lost"]
    print("")
    print("lost: %d of %d accepted; in more than one place: %d" % (len(lost["lost"]), lost["sent"], len(lost["duplicated"])))
    print("pii: %d leaked of %d planted (surfaces: tables, responses, %d model calls)"
          % (pii["pii_values_leaked"], pii["pii_values_planted"], pii["model_calls_checked"]))
    print("failures: %d / %d runnable captured, %d not run" % (fail["captured"], fail["runnable"], fail["not_run"]))
    for cid, f in ({} if quiet else fail["cases"]).items():
        print("  %s %-18s %s %s" % (cid, f["code"], f["result"], f["reason"]))
    print("approval: %s (concurrent pair: %s); outbox without approval: %d" % (
        "ok" if r["approval"]["ok"] else "FAILED", r["approval"].get("concurrent_statuses"),
        r["drafts"]["outbox_without_approval"]))
    print("request without webhook token: status %s, %s" % (r["webhook_token"]["no_token_status"],
                                                            "refused" if r["webhook_token"]["ok"] else "NOT REFUSED"))
    probes = r.get("classifier_probes", {})
    if probes.get("not_run"):
        print("model probes: not run (%s)" % probes["not_run"])
    else:
        print("model probes: %s" % ", ".join("%s %s %s" % (m, v["status"], "ok" if v["ok"] else "FAILED")
                                                   for m, v in probes.items() if m != "ok"))
    cost = r.get("cost") or {}
    if cost.get("computed"):
        print("cost: spent %.4f of %s USD; per 1,000 messages: %s USD (%d messages priced)" % (
            cost["spent_usd"], r["budget"]["max_usd"],
            "n/a" if cost["per_1000_messages_usd"] is None else "%.4f" % cost["per_1000_messages_usd"],
            cost["messages_priced"]))
    print("contract violations: %d; drafts with invented prices: %d" % (len(r["contract_violations"]),
                                                                       len(r["drafts"]["invented_price"])))
    tag = "" if cls["meaningful"] else " [not meaningful: mock model]"
    print("accuracy%s: %s (n=%d); macro-F1: %s" % (tag, pct(cls["accuracy"]), cls["n"], pct(cls["macro_f1"])))
    for field, s in r["extraction"]["fields"].items():
        print("  %s exact%s: %s" % (field, tag, pct(s["accuracy"])))
    print("latency p50/p95%s: %s / %s s" % (tag, r["latency_s"]["p50"], r["latency_s"]["p95"]))
    print("gates failed: %s" % (", ".join(r["gates_failed"]) or "none"))
    print("raw output: %s" % out_dir.relative_to(ROOT).as_posix())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--split", choices=("dev", "holdout"))
    ap.add_argument("--mode", choices=("mock", "live"), default="mock")
    ap.add_argument("--label", default="run")
    ap.add_argument("--base-url", default="http://127.0.0.1:5680")
    ap.add_argument("--mock-url", default="http://127.0.0.1:8099")
    ap.add_argument("--activation-wait", type=int, default=120)
    ap.add_argument("--n8n-version", default="2.49.9")
    ap.add_argument("--token-file", default=str(DEFAULT_TOKEN_FILE),
                    help="file with the webhook token (INBOX_TRIAGE_TOKEN overrides it)")
    ap.add_argument("--model", help="live: the model id the workflow asks for (checked against the proxy log)")
    ap.add_argument("--max-usd", type=float, help="live: required spending limit in USD for the whole run")
    ap.add_argument("--proxy-url", default="http://127.0.0.1:8098", help="live: where the logging proxy listens")
    ap.add_argument("--external-proxy", action="store_true", help="live: use a running eval/proxy.py")
    ap.add_argument("--prices", default=str(P.DEFAULT_PRICES))
    ap.add_argument("--validate", metavar="JSONL")
    args = ap.parse_args(argv)
    if args.validate:
        path = pathlib.Path(args.validate)
        split = "holdout" if path.name.startswith("holdout") else "dev"
        if split == "holdout" and not check_seal(path):
            print("seal mismatch", file=sys.stderr)
            return 2
        problems = validate_rows(load_rows(path), split)
        for p in problems:
            print(p)
        print("%s: %d problems" % (path.name, len(problems)))
        return 1 if problems else 0
    if not args.split:
        ap.error("--split is required unless --validate is given")
    if not all(P.is_loopback_url(u) for u in (args.base_url, args.mock_url, args.proxy_url)):
        print("refusing to run against a non-local URL", file=sys.stderr)
        return 2
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
