"""Live-mode pieces of eval/run.py, without n8n and without the network.

The live path from run() through the proxy to a model is covered end to end, with a fake n8n and
the mock standing in for the API, in test_run_live_e2e.py; these tests cover single decisions.
"""

import argparse
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import subprocess
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
import run as R  # noqa: E402

PRICED = {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 5.0,
          "source_url": "https://example.com/pricing", "checked_on": "2026-12-06"}
PRICES = {"model-a": PRICED, "model-null": {"input_usd_per_mtok": None, "output_usd_per_mtok": None,
                                            "source_url": None, "checked_on": None}}


def args(**kw):
    base = dict(max_usd=1.0, model="model-a")
    base.update(kw)
    return argparse.Namespace(**base)


DEFAULT_USAGE = {"input_tokens": 1000, "output_tokens": 100}  # 0.0015 USD at PRICED


def call(n, model="model-a", usage="default", status=200, **extra):
    return {"n": n, "model": model, "status": status,
            "usage": dict(DEFAULT_USAGE) if usage == "default" else usage, **extra}


class PrecheckTest(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(R.live_precheck(args(), PRICES), [])

    def test_limit_is_required(self):
        for value in (None, 0, -0.5, float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertTrue(any("--max-usd" in p for p in R.live_precheck(args(max_usd=value), PRICES)))

    def test_model_is_required(self):
        self.assertTrue(any("--model" in p for p in R.live_precheck(args(model=None), PRICES)))

    def test_missing_price_is_left_to_confirm(self):
        for model in ("model-null", "claude-unknown"):
            with self.subTest(model=model):
                [problem] = R.live_precheck(args(model=model), PRICES)
                self.assertIn("[confirmar]", problem)

    def test_repo_prices_for_the_two_planned_models(self):
        # The two models of the comparison (SPEC 11.5) are priced, each with its source and date;
        # the older ids stay null and a live run with them does not start.
        prices = R.P.load_prices()
        for model in ("claude-haiku-5-5", "claude-sonnet-5-5"):
            with self.subTest(model=model):
                entry = R.P.price_for(model, prices)
                self.assertIsNotNone(entry)
                self.assertTrue(entry["source_url"].startswith("https://platform.claude.com/"))
                self.assertEqual(entry["checked_on"], "2026-12-06")
                self.assertEqual(R.live_precheck(args(model=model), prices), [])
        for model in ("claude-haiku-4-5", "claude-sonnet-4-5"):
            with self.subTest(model=model):
                self.assertIsNone(R.P.price_for(model, prices))
                self.assertTrue(R.live_precheck(args(model=model), prices))


class MainRefusesTest(unittest.TestCase):
    """main() must refuse a live run before any network call (no n8n, no proxy is running here)."""

    def run_main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = R.main(argv)
        return code, err.getvalue()

    def test_without_limit(self):
        code, err = self.run_main(["--split", "dev", "--mode", "live", "--model", "claude-haiku-5-5"])
        self.assertEqual(code, 2)
        self.assertIn("--max-usd is required", err)

    def test_without_price(self):
        # A prices file of its own, with a null entry: a priced model would get past the precheck and
        # start the proxy towards the real API.
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "prices.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"models": {"model-null": PRICES["model-null"]}}, fh)
            code, err = self.run_main(["--split", "dev", "--mode", "live", "--model", "model-null",
                                       "--max-usd", "1", "--prices", path])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(code, 2)
        self.assertIn("no complete price", err)

    def test_limit_that_is_not_a_finite_positive_number(self):
        for value in ("nan", "inf", "0"):
            with self.subTest(value=value):
                code, err = self.run_main(["--split", "dev", "--mode", "live", "--model", "claude-haiku-5-5",
                                           "--max-usd", value])
                self.assertEqual(code, 2)
                self.assertIn("--max-usd is required", err)

    def test_lookalike_local_urls(self):
        for flag in ("--proxy-url", "--base-url", "--mock-url"):
            for url in ("http://127.0.0.1:8098@evil.test", "http://localhost.evil.test:8098", "http://127.0.0.1"):
                with self.subTest(flag=flag, url=url):
                    code, err = self.run_main(["--split", "dev", "--mode", "live", "--model", "x", "--max-usd", "1",
                                               flag, url])
                    self.assertEqual(code, 2)
                    self.assertIn("non-local", err)

    def test_non_local_proxy(self):
        code, err = self.run_main(["--split", "dev", "--mode", "live", "--model", "x", "--max-usd", "1",
                                   "--proxy-url", "https://api.anthropic.com"])
        self.assertEqual(code, 2)
        self.assertIn("non-local", err)


class BlindTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, name, **meta):
        os.makedirs(os.path.join(self.root, name))
        with open(os.path.join(self.root, name, "run.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

    def test_first_holdout_run_per_model_and_mode_is_blind(self):
        self.write("dev", split="dev", mode="live", blind=None, model_key="model-a")
        self.write("old", split="holdout", mode="mock", blind="phase 4")  # the format before phase 4
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-a", self.root), [])
        self.write("blind-a", split="holdout", mode="live", blind=True, model_key="model-a", complete=False)
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-a", self.root), ["blind-a"])
        # another model, or the mock run at the same commit, still gets its own blind run
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-b", self.root), [])
        self.assertEqual(R.prior_blind_runs("holdout", "mock", "mock", self.root), [])

    def test_a_blind_run_that_dies_after_the_stub_still_counts(self):
        import datetime as dt
        run_args = argparse.Namespace(split="holdout", mode="live", label="blind-a")
        started = dt.datetime(2026, 12, 6, tzinfo=dt.timezone.utc)
        out_dir = R.new_out_dir(run_args, "r1", started, root=self.root)
        R.write_stub(out_dir, run_args, "r1", started, {"model_key": "model-a", "blind": True, "post_fix": False})
        # nothing else is written (the run died): the next run for this model is post-fix
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-a", self.root), [out_dir.name])
        with open(os.path.join(out_dir, "run.json"), encoding="utf-8") as fh:
            self.assertIs(json.load(fh)["complete"], False)

    def test_post_fix_runs_do_not_count_as_blind(self):
        self.write("post", split="holdout", mode="live", blind=False, model_key="model-a")
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-a", self.root), [])

    def test_unreadable_run_json_is_skipped(self):
        os.makedirs(os.path.join(self.root, "broken"))
        with open(os.path.join(self.root, "broken", "run.json"), "w") as fh:
            fh.write("{")
        self.assertEqual(R.prior_blind_runs("holdout", "live", "model-a", self.root), [])


class GitCommitTest(unittest.TestCase):
    """The blind gate needs workflows/ and eval/ committed; if git cannot say so, they count as dirty."""

    def fake_git(self, head=(0, "abc123\n"), status=(0, "")):
        def run(cmd, **kw):
            code, out = head if "rev-parse" in cmd else status
            return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="fatal: something")
        return mock.patch.object(R.subprocess, "run", side_effect=run)

    def test_clean_and_dirty(self):
        with self.fake_git():
            self.assertEqual(R.git_commit(), {"commit": "abc123", "workflows_or_eval_dirty": False})
        with self.fake_git(status=(0, " M workflows/inbox-triage.json\n")):
            self.assertIs(R.git_commit()["workflows_or_eval_dirty"], True)

    def test_a_failing_git_status_is_not_clean(self):
        with self.fake_git(status=(128, "")):
            self.assertIsNone(R.git_commit()["workflows_or_eval_dirty"])

    def test_a_failing_rev_parse_gives_no_commit(self):
        with self.fake_git(head=(128, "HEAD\n")):
            info = R.git_commit()
        self.assertIsNone(info["commit"])
        self.assertIsNone(info["workflows_or_eval_dirty"])

    def test_outside_a_repository(self):
        tmp = tempfile.mkdtemp()
        try:
            env = dict(os.environ, GIT_CEILING_DIRECTORIES=os.path.dirname(tmp))
            with mock.patch.object(R, "ROOT", R.pathlib.Path(tmp)), mock.patch.dict(os.environ, env):
                self.assertIsNone(R.git_commit()["workflows_or_eval_dirty"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class CostTest(unittest.TestCase):
    def test_spent_and_per_message(self):
        calls = [call(0), call(1), call(2, usage={"input_tokens": 2000, "output_tokens": 0}),
                 call(3, status=400, usage=None, refused="spending limit")]
        spend = R.run_cost(calls, PRICES)
        self.assertAlmostEqual(spend["spent_usd"], 0.0015 + 0.0015 + 0.002)
        self.assertEqual(spend["unpriced_calls"], 0)
        self.assertEqual(spend["unreadable_usage"], 0)
        cases = [{"kind": "classify", "calls": [0, 2], "sends": [{}]},
                 {"kind": "classify", "calls": [2, 3], "sends": [{}]},
                 {"kind": "failure", "calls": [3, 4], "sends": [{}]},
                 {"kind": "failure", "sends": [], "not_run": "model fault"}]
        costs = R.message_costs(cases, spend["by_n"])
        self.assertEqual(len(costs), 2)
        self.assertAlmostEqual(costs[0], 0.003)
        self.assertAlmostEqual(costs[1], 0.002)

    def test_flags_what_it_cannot_price(self):
        calls = [call(0, model="model-null"), call(1, usage={}, status=200),
                 call(2, usage={"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 5})]
        spend = R.run_cost(calls, PRICES)
        self.assertEqual(spend["unpriced_calls"], 1)
        self.assertEqual(spend["unreadable_usage"], 1)
        self.assertEqual(spend["cache_tokens"], 5)

    def test_dated_snapshot_answers_use_the_alias_price(self):
        spend = R.run_cost([call(0, response_model="model-a-20260101")], PRICES)
        self.assertEqual(spend["unpriced_calls"], 0)

    def test_unlisted_answer_id_uses_the_price_of_the_model_asked_for(self):
        spend = R.run_cost([call(0, response_model="model-a-v2-unlisted")], PRICES)
        self.assertEqual(spend["unpriced_calls"], 0)
        self.assertAlmostEqual(spend["spent_usd"], 0.0015)


class PreflightTest(unittest.TestCase):
    def test_ok(self):
        self.assertIsNone(R.preflight_problem(200, [call(0), call(1)], "model-a"))

    def test_no_calls_means_the_credential_bypasses_the_proxy(self):
        self.assertIn("does not point to the proxy", R.preflight_problem(200, [], "model-a"))

    def test_other_model(self):
        problem = R.preflight_problem(200, [call(0, model="claude-haiku-4-5")], "claude-haiku-5-5")
        self.assertIn("asks for claude-haiku-4-5", problem)

    def test_refused_or_failed(self):
        self.assertIn("refused", R.preflight_problem(502, [call(0, status=400, usage=None,
                                                                refused="spending limit")], "model-a"))
        self.assertIn("answered 502", R.preflight_problem(502, [call(0)], "model-a"))


class LiveComputeTest(unittest.TestCase):
    """compute() on a live run: model faults are not run and do not fail the failure gate."""

    def test_model_faults_are_not_run(self):
        rows = [{"id": "dev-057", "expected": {"kind": "failure", "failure_code": "MODEL_TIMEOUT", "pii": []}},
                {"id": "dev-058", "expected": {"kind": "failure", "failure_code": "MODEL_BAD_OUTPUT", "pii": []}}]
        cases = [{"case_id": r["id"], "kind": "failure", "message_id": None, "sends": [], "not_run": "model fault"}
                 for r in rows]
        result = R.compute(rows, cases, {}, {}, [], "live", 0, {"checked": False, "no_token_status": 403})
        self.assertEqual(result["failures"]["not_run"], 2)
        self.assertEqual(result["failures"]["runnable"], 0)
        self.assertFalse(any("failure" in g for g in result["gates_failed"]))


class QuietSummaryTest(unittest.TestCase):
    def test_holdout_summary_has_no_per_case_lines(self):
        result = {
            "classification": {"meaningful": True, "accuracy": 0.5, "n": 2, "macro_f1": 0.4},
            "pii": {"pii_values_leaked": 0, "pii_values_planted": 1, "model_calls_checked": 3},
            "failures": {"captured": 1, "runnable": 1, "not_run": 0,
                         "cases": {"hold-131": {"code": "MISSING_FIELD", "result": "captured", "reason": ""}}},
            "lost": {"lost": [], "sent": 2, "duplicated": []},
            "approval": {"ok": True}, "drafts": {"outbox_without_approval": 0, "invented_price": []},
            "webhook_token": {"no_token_status": 403, "ok": True}, "contract_violations": [],
            "classifier_probes": {"ok": None, "not_run": "needs the mock"},
            "extraction": {"fields": {}}, "latency_s": {"p50": 1, "p95": 2}, "gates_failed": [],
            "cost": {"computed": True, "spent_usd": 0.01, "per_1000_messages_usd": 5.0, "messages_priced": 2},
            "budget": {"max_usd": 1.0},
        }
        out = io.StringIO()

        class Dir:
            def relative_to(self, _):
                return self

            def as_posix(self):
                return "measurements/x"

        with contextlib.redirect_stdout(out):
            R.print_summary(result, Dir(), quiet=True)
        self.assertNotIn("hold-131", out.getvalue())
        self.assertIn("model probes: not run", out.getvalue())
        self.assertIn("per 1,000 messages: 5.0000 USD", out.getvalue())


if __name__ == "__main__":
    unittest.main()
