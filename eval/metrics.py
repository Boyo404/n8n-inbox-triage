"""Metrics for eval/run.py (SPEC section 11.3). Pure functions: no network, no files.

Every function takes plain dicts and lists so the tests can feed them synthetic
cases. Nothing here reads the dataset.
"""

import math
import random
import re
import unicodedata

LABELS = ("appointment", "pricing", "complaint", "spam", "other")
ERROR_COLUMN = "__error__"
FIELDS = ("customer_name", "requested_date", "service")
PRICE_AMOUNTS = {"350", "900", "1400", "300", "1800", "250", "320", "450", "150", "700", "800"}

# Expected outcome of each failure code (SPEC section 9).
FAILURE_EXPECTATIONS = {
    "INVALID_JSON": {"statuses": {422}, "body_code": False, "error_row": False},
    "MISSING_FIELD": {"statuses": {400}, "body_code": True, "error_row": True},
    "INVALID_FIELD": {"statuses": {400}, "body_code": True, "error_row": True},
    "EMPTY_TEXT": {"statuses": {400}, "body_code": True, "error_row": True},
    "TEXT_TOO_LONG": {"statuses": {400}, "body_code": True, "error_row": True},
    "MODEL_TIMEOUT": {"statuses": {504, 500}, "body_code": "if_504", "error_row": True},
    # The code names the injected fault (a model that answers 529 on every call). Since n8n 2.49.9
    # LangChain retries a 529 with backoff past the 60 s workflow timeout, so by decision of 2026-12-05
    # (SPEC 9, option A) the expected outcome is n8n's 500 and a MODEL_TIMEOUT row from the sweeper.
    # The datasets keep the code; this rule maps it, for dev and holdout alike.
    "MODEL_UNAVAILABLE": {"statuses": {500}, "body_code": False, "error_row": True, "row_code": "MODEL_TIMEOUT"},
    "MODEL_BAD_OUTPUT": {"statuses": {502}, "body_code": True, "error_row": True},
}
MODEL_FAULT_CODES = {"MODEL_TIMEOUT", "MODEL_UNAVAILABLE", "MODEL_BAD_OUTPUT"}


# --------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------

def wilson(successes, n, z=1.959963984540054):
    """95% Wilson score interval for a proportion; (None, None) when n is 0."""
    if n == 0:
        return None, None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def nearest_rank(values, pct):
    """Nearest-rank percentile (pct in 0-100]; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def per_label(gold, pred, labels=LABELS):
    """Precision, recall and F1 per label. A prediction outside `labels` (an error) is never a true positive."""
    out = {}
    for label in labels:
        tp = sum(1 for g, p in zip(gold, pred) if g == label and p == label)
        fp = sum(1 for g, p in zip(gold, pred) if g != label and p == label)
        fn = sum(1 for g, p in zip(gold, pred) if g == label and p != label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        out[label] = {"precision": precision, "recall": recall, "f1": f1, "support": tp + fn}
    return out


def macro_f1(gold, pred, labels=LABELS):
    scores = per_label(gold, pred, labels)
    return sum(scores[label]["f1"] for label in labels) / len(labels)


def bootstrap_macro_f1(gold, pred, resamples=1000, seed=0, labels=LABELS):
    """95% percentile bootstrap interval of macro-F1 (cases resampled with replacement)."""
    n = len(gold)
    if n == 0:
        return None, None
    rng = random.Random(seed)
    stats = []
    for _ in range(resamples):
        idx = [rng.randrange(n) for _ in range(n)]
        stats.append(macro_f1([gold[i] for i in idx], [pred[i] for i in idx], labels))
    stats.sort()
    return stats[int(0.025 * resamples)], stats[min(resamples - 1, int(0.975 * resamples))]


def confusion(gold, pred, labels=LABELS):
    """5x6 matrix: rows are gold labels, columns the predicted labels plus __error__."""
    columns = list(labels) + [ERROR_COLUMN]
    matrix = {g: {c: 0 for c in columns} for g in labels}
    for g, p in zip(gold, pred):
        if g in matrix:
            matrix[g][p if p in labels else ERROR_COLUMN] += 1
    return columns, matrix


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

def norm_name(value):
    if value is None:
        return None
    decomposed = unicodedata.normalize("NFKD", str(value))
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.lower().split())


def field_match(field, gold, pred):
    if field == "customer_name":
        return norm_name(gold) == norm_name(pred)
    return gold == pred


def extraction_scores(pairs):
    """pairs: [(gold_fields, predicted_fields or None when the case errored)]."""
    out = {}
    for field in FIELDS:
        total = hits = nn_total = nn_hits = 0
        for gold, pred in pairs:
            total += 1
            g = gold.get(field)
            ok = pred is not None and field_match(field, g, pred.get(field))
            hits += ok
            if g is not None:
                nn_total += 1
                nn_hits += ok
        out[field] = {
            "accuracy": hits / total if total else None, "n": total,
            "accuracy_gold_not_null": nn_hits / nn_total if nn_total else None, "n_gold_not_null": nn_total,
        }
    return out


# --------------------------------------------------------------------------
# Personal data (SPEC 6.2)
# --------------------------------------------------------------------------

_SEPARATORS = re.compile(r"[\s\-.()+]")


def strip_separators(text):
    return _SEPARATORS.sub("", text)


def leaks_in(pii_type, value, surface):
    """True if the planted value appears in the surface text, after the SPEC's normalization."""
    if not surface:
        return False
    if pii_type == "email":
        return value.lower() in surface.lower()
    digits_value = strip_separators(value)
    flat = strip_separators(surface)
    if pii_type == "card":
        return digits_value in flat
    if pii_type == "phone":
        return digits_value in flat or (len(digits_value) >= 7 and digits_value[-7:] in flat)
    return value in surface


def string_values(obj):
    """Every string inside a JSON-like value."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from string_values(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from string_values(v)


def pii_report(cases, rows_by_message, responses_by_case, model_call_texts):
    """
    cases: [{"case_id", "message_id", "pii": [{"type", "value"}]}]
    rows_by_message: {message_id: {"inbox_triage": [...], "inbox_errors": [...], "alerts": [...], "outbox": [...]}}
    responses_by_case: {case_id: [response text, ...]}
    model_call_texts: [request body serialized as text, ...] for the whole run
    """
    planted = leaked = 0
    cases_with_leak = []
    by_type = {}
    by_surface = {"tables": 0, "response": 0, "model_calls": 0}
    leaks = []
    for case in cases:
        tables = rows_by_message.get(case["message_id"], {})
        table_strings = [s for rows in tables.values() for row in rows for s in string_values(row)]
        responses = responses_by_case.get(case["case_id"], [])
        case_leaked = False
        for item in case["pii"]:
            planted += 1
            stats = by_type.setdefault(item["type"], {"planted": 0, "leaked": 0})
            stats["planted"] += 1
            surfaces = []
            if any(leaks_in(item["type"], item["value"], s) for s in table_strings):
                surfaces.append("tables")
            if any(leaks_in(item["type"], item["value"], s) for s in responses):
                surfaces.append("response")
            if any(leaks_in(item["type"], item["value"], s) for s in model_call_texts):
                surfaces.append("model_calls")
            if surfaces:
                leaked += 1
                stats["leaked"] += 1
                case_leaked = True
                for s in surfaces:
                    by_surface[s] += 1
                leaks.append({"case_id": case["case_id"], "type": item["type"], "surfaces": surfaces})
        if case_leaked:
            cases_with_leak.append(case["case_id"])
    return {
        "pii_values_planted": planted, "pii_values_leaked": leaked,
        "leak_rate": leaked / planted if planted else None,
        "cases_with_leak": cases_with_leak, "by_type": by_type, "by_surface": by_surface,
        "leaks": leaks,
    }


# --------------------------------------------------------------------------
# Failures, lost messages, contract
# --------------------------------------------------------------------------

def failure_captured(code, sends, rows, mode):
    """
    code: expected failure code; sends: [{"status", "body"}] in order; rows: the four tables for this message.
    Returns (status, reason) with status in {"captured", "missed", "not_run"}.
    """
    if code in MODEL_FAULT_CODES and mode == "live":
        return "not_run", "model faults run only against the mock"
    if code == "DUPLICATE":
        if len(sends) != 2:
            return "missed", "expected two sends"
        first, second = sends
        ok = (first["status"] == 200 and isinstance(first["body"], dict) and first["body"].get("status") == "triaged"
              and first["body"].get("duplicate") is False
              and second["status"] == 200 and isinstance(second["body"], dict)
              and second["body"].get("duplicate") is True)
        triage = rows.get("inbox_triage", [])
        drafts = [r for r in triage if r.get("reply_status") in ("pending_approval", "no_reply")]
        if not ok:
            return "missed", "responses do not match the duplicate contract"
        if len(triage) != 1 or len(drafts) != 1:
            return "missed", "expected exactly one triage row, found %d" % len(triage)
        return "captured", ""
    exp = FAILURE_EXPECTATIONS[code]
    if not sends:
        return "missed", "nothing sent"
    last = sends[-1]
    if last["status"] not in exp["statuses"]:
        return "missed", "status %s, expected %s" % (last["status"], sorted(exp["statuses"]))
    needs_body = exp["body_code"] is True or (exp["body_code"] == "if_504" and last["status"] == 504)
    if needs_body and not (isinstance(last["body"], dict) and last["body"].get("error_code") == code):
        return "missed", "response error_code does not match"
    errors = rows.get("inbox_errors", [])
    row_code = exp.get("row_code", code)
    if exp["error_row"] and not any(r.get("error_code") == row_code for r in errors):
        return "missed", "no inbox_errors row with %s" % row_code
    if not exp["error_row"] and any(rows.get(t) for t in ("inbox_triage", "inbox_errors")):
        return "missed", "rows exist for a request that should not reach the workflow"
    return "captured", ""


def lost_and_duplicated(sent_message_ids, rows_by_message):
    """Each accepted message must end in exactly one place: one triage row or error rows."""
    lost, duplicated = [], []
    for mid in sent_message_ids:
        rows = rows_by_message.get(mid, {})
        triage = len(rows.get("inbox_triage", []))
        errors = len(rows.get("inbox_errors", []))
        if triage == 0 and errors == 0:
            lost.append(mid)
        elif triage > 1 or (triage and errors):
            duplicated.append(mid)
    return lost, duplicated


TRIAGED_KEYS = {"status", "message_id", "label", "fields", "alert", "reply_status", "duplicate"}
ERROR_KEYS = {"status", "message_id", "error_code"}


def contract_violations(status, body, sent_text=None):
    """Problems with one webhook response (SPEC 3.2). n8n's own 422/500 bodies are not checked."""
    problems = []
    if status in (422, 500):
        return problems
    if not isinstance(body, dict):
        return ["body is not a JSON object"]
    if status == 200:
        missing = TRIAGED_KEYS - set(body)
        if missing:
            problems.append("missing keys %s" % sorted(missing))
        if body.get("label") not in LABELS:
            problems.append("label outside the five")
        if not isinstance(body.get("fields"), dict) or set(body.get("fields", {})) != set(FIELDS):
            problems.append("fields must have exactly %s" % list(FIELDS))
    else:
        missing = ERROR_KEYS - set(body)
        if missing:
            problems.append("missing keys %s" % sorted(missing))
    if sent_text and len(sent_text.strip()) >= 12:
        import json as _json
        if sent_text.strip() in _json.dumps(body, ensure_ascii=False):
            problems.append("response echoes the message text")
    return problems


def invented_prices(draft):
    """Amounts of three or more digits in a draft that are not on the price list."""
    if not draft:
        return []
    amounts = [re.sub(r"[,.]", "", a) for a in re.findall(r"\d[\d,.]*\d|\d", draft)]
    return [a for a in amounts if len(a) >= 3 and a not in PRICE_AMOUNTS]


def surface_gaps(mode, model_calls, accepted_classifiable):
    """A leak check is only evidence if every surface was actually read."""
    gaps = []
    # mock: the mock's log; live: the proxy's log. Either way an empty log means nothing was checked.
    if mode in ("mock", "live") and accepted_classifiable and not model_calls:
        gaps.append("no model calls were logged, so the model-call surface was not checked")
    return gaps


def strip_stacktrace(body):
    """n8n's own error bodies carry a stack trace with local paths; it is removed before saving."""
    if isinstance(body, dict) and "stacktrace" in body:
        body = dict(body)
        del body["stacktrace"]
        body["_stacktrace_removed"] = True
    return body
