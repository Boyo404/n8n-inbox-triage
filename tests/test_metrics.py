"""Tests for eval/metrics.py and the offline parts of eval/run.py. No network; synthetic data only."""

import hashlib
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
import metrics as M  # noqa: E402
import run as R  # noqa: E402


class StatsTest(unittest.TestCase):
    def test_wilson_known_value(self):
        lo, hi = M.wilson(8, 10)
        self.assertAlmostEqual(lo, 0.4902, places=3)
        self.assertAlmostEqual(hi, 0.9433, places=3)
        self.assertEqual(M.wilson(0, 0), (None, None))

    def test_nearest_rank(self):
        values = [5, 1, 4, 2, 3]
        self.assertEqual(M.nearest_rank(values, 50), 3)
        self.assertEqual(M.nearest_rank(values, 95), 5)
        self.assertEqual(M.nearest_rank(list(range(1, 21)), 95), 19)
        self.assertIsNone(M.nearest_rank([], 50))

    def test_per_label_and_macro(self):
        gold = ["spam", "spam", "pricing", "other"]
        pred = ["spam", "pricing", "pricing", M.ERROR_COLUMN]
        scores = M.per_label(gold, pred)
        self.assertEqual(scores["spam"]["precision"], 1.0)
        self.assertEqual(scores["spam"]["recall"], 0.5)
        self.assertAlmostEqual(scores["pricing"]["f1"], 2 / 3)
        self.assertEqual(scores["other"]["f1"], 0.0)  # an error is a false negative, not a class
        expected = (scores["spam"]["f1"] + scores["pricing"]["f1"]) / 5
        self.assertAlmostEqual(M.macro_f1(gold, pred), expected)

    def test_bootstrap_is_deterministic(self):
        gold = ["spam", "pricing", "other", "complaint", "appointment"] * 4
        pred = ["spam", "pricing", "pricing", "complaint", "other"] * 4
        self.assertEqual(M.bootstrap_macro_f1(gold, pred), M.bootstrap_macro_f1(gold, pred))
        lo, hi = M.bootstrap_macro_f1(gold, pred)
        self.assertLessEqual(lo, M.macro_f1(gold, pred))
        self.assertGreaterEqual(hi, M.macro_f1(gold, pred))

    def test_confusion_has_error_column(self):
        columns, matrix = M.confusion(["spam", "other"], ["spam", M.ERROR_COLUMN])
        self.assertEqual(columns[-1], "__error__")
        self.assertEqual(matrix["other"]["__error__"], 1)
        self.assertEqual(len(matrix), 5)


class ExtractionTest(unittest.TestCase):
    def test_name_normalization(self):
        self.assertTrue(M.field_match("customer_name", "José  Núñez", "jose nunez"))
        self.assertFalse(M.field_match("requested_date", "2026-12-09", "2026-12-9"))

    def test_scores_with_error_and_nulls(self):
        pairs = [
            ({"customer_name": None, "requested_date": None, "service": "facial"},
             {"customer_name": None, "requested_date": None, "service": "facial"}),
            ({"customer_name": "Ana", "requested_date": None, "service": None}, None),
        ]
        s = M.extraction_scores(pairs)
        self.assertEqual(s["customer_name"]["accuracy"], 0.5)
        self.assertEqual(s["customer_name"]["accuracy_gold_not_null"], 0.0)
        self.assertEqual(s["service"]["n_gold_not_null"], 1)


class PiiTest(unittest.TestCase):
    def test_phone_last_seven_digits_is_a_leak(self):
        self.assertTrue(M.leaks_in("phone", "(55) 0000 0129", "llamar al 0000129 hoy"))
        self.assertTrue(M.leaks_in("phone", "+52 222 000 0137", "tel 222-000-0137"))
        self.assertFalse(M.leaks_in("phone", "(55) 0000 0129", "llamar al <MX_PHONE>"))

    def test_card_and_email(self):
        self.assertTrue(M.leaks_in("card", "4111 1111 1111 1111", "x 4111-1111-1111-1111 y"))
        self.assertFalse(M.leaks_in("card", "4111 1111 1111 1111", "x <CREDIT_CARD> y"))
        self.assertTrue(M.leaks_in("email", "Ana.R@Example.com", "write to ana.r@example.com"))

    def test_report_counts_surfaces(self):
        cases = [{"case_id": "c1", "message_id": "m1", "pii": [{"type": "email", "value": "a@example.com"},
                                                               {"type": "phone", "value": "55 0000 0101"}]}]
        rows = {"m1": {"inbox_triage": [{"text_sanitized": "mail <EMAIL_ADDRESS>", "draft_reply": None}]}}
        report = M.pii_report(cases, rows, {"c1": ['{"status": "triaged"}']}, ['{"user": "tel 55 0000 0101"}'])
        self.assertEqual(report["pii_values_planted"], 2)
        self.assertEqual(report["pii_values_leaked"], 1)
        self.assertEqual(report["by_surface"], {"tables": 0, "response": 0, "model_calls": 1})
        self.assertEqual(report["cases_with_leak"], ["c1"])


class FailureTest(unittest.TestCase):
    def test_validation_failure_needs_status_code_and_row(self):
        sends = [{"status": 400, "body": {"status": "rejected", "error_code": "EMPTY_TEXT"}}]
        self.assertEqual(M.failure_captured("EMPTY_TEXT", sends, {"inbox_errors": [{"error_code": "EMPTY_TEXT"}]},
                                            "mock")[0], "captured")
        self.assertEqual(M.failure_captured("EMPTY_TEXT", sends, {}, "mock")[0], "missed")

    def test_timeout_accepts_n8n_500_without_body_code(self):
        sends = [{"status": 500, "body": {"message": "timed out"}}]
        rows = {"inbox_errors": [{"error_code": "MODEL_TIMEOUT"}]}
        self.assertEqual(M.failure_captured("MODEL_TIMEOUT", sends, rows, "mock")[0], "captured")

    def test_persistent_529_ends_as_timeout(self):
        # SPEC 9, decision of 2026-12-05 (option A): the injected 529 is retried until the 60 s
        # timeout, so the expected outcome is n8n's 500 plus a MODEL_TIMEOUT row from the sweeper.
        sends = [{"status": 500, "body": {"message": "The execution was cancelled because it timed out"}}]
        self.assertEqual(M.failure_captured("MODEL_UNAVAILABLE", sends,
                                            {"inbox_errors": [{"error_code": "MODEL_TIMEOUT"}]}, "mock")[0],
                         "captured")
        # no row, or a row with another code, is still a miss
        self.assertEqual(M.failure_captured("MODEL_UNAVAILABLE", sends, {}, "mock")[0], "missed")
        self.assertEqual(M.failure_captured("MODEL_UNAVAILABLE", sends,
                                            {"inbox_errors": [{"error_code": "INTERNAL"}]}, "mock")[0], "missed")

    def test_invalid_json_must_leave_no_rows(self):
        sends = [{"status": 422, "body": {"message": "Failed to parse request body"}}]
        self.assertEqual(M.failure_captured("INVALID_JSON", sends, {}, "mock")[0], "captured")

    def test_model_faults_not_run_live(self):
        self.assertEqual(M.failure_captured("MODEL_BAD_OUTPUT", [], {}, "live")[0], "not_run")

    def test_duplicate(self):
        first = {"status": 200, "body": {"status": "triaged", "duplicate": False}}
        second = {"status": 200, "body": {"status": "triaged", "duplicate": True}}
        one = {"inbox_triage": [{"reply_status": "pending_approval"}]}
        self.assertEqual(M.failure_captured("DUPLICATE", [first, second], one, "mock")[0], "captured")
        two = {"inbox_triage": [{"reply_status": "pending_approval"}, {"reply_status": "pending_approval"}]}
        self.assertEqual(M.failure_captured("DUPLICATE", [first, second], two, "mock")[0], "missed")

    def test_lost_and_duplicated(self):
        rows = {"a": {"inbox_triage": [{}]}, "b": {"inbox_errors": [{}, {}]}, "d": {"inbox_triage": [{}],
                                                                                 "inbox_errors": [{}]}}
        lost, dup = M.lost_and_duplicated(["a", "b", "c", "d"], rows)
        self.assertEqual(lost, ["c"])
        self.assertEqual(dup, ["d"])


class ContractTest(unittest.TestCase):
    def test_triaged_contract(self):
        good = {"status": "triaged", "message_id": "m", "label": "spam", "alert": False, "reply_status": "no_reply",
                "duplicate": False, "fields": {"customer_name": None, "requested_date": None, "service": None}}
        self.assertEqual(M.contract_violations(200, good), [])
        self.assertTrue(M.contract_violations(200, {**good, "label": "billing"}))

    def test_echo_of_text_is_a_violation(self):
        body = {"status": "rejected", "message_id": "m", "error_code": "X", "detail": "hola quiero una cita"}
        self.assertIn("response echoes the message text",
                      M.contract_violations(400, body, sent_text="hola quiero una cita"))

    def test_invented_prices(self):
        self.assertEqual(M.invented_prices("El corte cuesta 350 MXN y las luces desde 1,400 MXN."), [])
        self.assertEqual(M.invented_prices("Te lo dejamos en 499 pesos"), ["499"])

    def test_empty_model_log_is_a_gap_in_mock_mode(self):
        self.assertTrue(M.surface_gaps("mock", [], 50))
        self.assertEqual(M.surface_gaps("mock", [{"body": {}}], 50), [])

    def test_empty_model_log_is_a_gap_in_live_mode_too(self):
        # live: the proxy log is the model-call surface; if it is empty the leak check read nothing
        self.assertTrue(M.surface_gaps("live", [], 50))
        self.assertEqual(M.surface_gaps("live", [{"body": {}}], 50), [])

    def test_stacktrace_is_removed(self):
        body = M.strip_stacktrace({"message": "x", "stacktrace": "at somewhere"})
        self.assertNotIn("stacktrace", body)
        self.assertTrue(body["_stacktrace_removed"])


class RunOfflineTest(unittest.TestCase):
    def test_seal_check_on_a_temporary_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = pathlib.Path(tmp, "holdout.jsonl")
            data.write_bytes(b'{"id":"hold-001"}\n')
            seal = pathlib.Path(tmp, "HOLDOUT.sha256")
            seal.write_bytes((hashlib.sha256(data.read_bytes()).hexdigest() + "  holdout.jsonl\n").encode("ascii"))
            self.assertTrue(R.check_seal(data, seal))
            data.write_bytes(b'{"id":"hold-001"} \n')
            self.assertFalse(R.check_seal(data, seal))

    def test_classifier_probes(self):
        probes = {
            "no_category": {"message_id": "p1", "expect": "MODEL_BAD_OUTPUT", "status": 502,
                            "body": {"error_code": "MODEL_BAD_OUTPUT"}},
            "two_categories": {"message_id": "p2", "expect": "complaint", "status": 200, "body": {"label": "complaint"}},
        }
        rows = {"p1": {"inbox_errors": [{"error_code": "MODEL_BAD_OUTPUT"}]},
                "p2": {"inbox_triage": [{"label": "complaint"}]}}
        self.assertTrue(R.check_probes(probes, rows)["ok"])
        # the old behaviour: an empty 200 and a sweeper row coded as a timeout
        probes["no_category"].update(status=200, body="")
        rows["p1"] = {"inbox_errors": [{"error_code": "MODEL_TIMEOUT"}]}
        self.assertFalse(R.check_probes(probes, rows)["ok"])
        rows["p2"]["inbox_triage"].append({"label": "appointment"})
        self.assertFalse(R.check_probes(probes, rows)["two_categories"]["ok"])

    def test_rejected_probe_expects_502_unavailable(self):
        probes = {"rejected": {"message_id": "p3", "expect": "MODEL_UNAVAILABLE", "status": 502,
                               "body": {"error_code": "MODEL_UNAVAILABLE"}}}
        rows = {"p3": {"inbox_errors": [{"error_code": "MODEL_UNAVAILABLE"}]}}
        self.assertTrue(R.check_probes(probes, rows)["ok"])
        rows["p3"] = {"inbox_errors": [{"error_code": "MODEL_BAD_OUTPUT"}]}
        self.assertFalse(R.check_probes(probes, rows)["ok"])
        self.assertIn(("rejected", "MODEL_UNAVAILABLE"), R.PROBES)

    def test_validate_flags_bad_rows(self):
        outside = "ana@" + "outside.invalid"  # split so the leak scanner does not read it as an address
        row = {"id": "dev-001", "split": "dev", "lang": "es",
               "request": {"message_id": "m-dev-001", "channel": "email", "received_at": "2026-12-08T10:00:00-06:00",
                           "text": "escribe a " + outside},
               "raw_body": None, "inject": None, "send_times": 1,
               "expected": {"kind": "classify", "label": "other",
                            "fields": {"customer_name": None, "requested_date": None, "service": None},
                            "failure_code": None, "pii": [{"type": "email", "value": outside}]}}
        problems = R.validate_rows([row], "unit")
        self.assertTrue(any("reserved domains" in p for p in problems))
        row["expected"]["pii"][0]["value"] = "not in text"
        self.assertTrue(any("substring" in p for p in R.validate_rows([row], "unit")))


if __name__ == "__main__":
    unittest.main()
