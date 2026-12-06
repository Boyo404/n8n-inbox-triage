"""eval/run.py --mode live end to end, without n8n and without the network.

The chain is the real one from the proxy on: run() starts eval/proxy.py in process, the proxy
forwards to eval/mock_llm.py on 127.0.0.1 (standing in for api.anthropic.com), and a small fake
n8n on 127.0.0.1 plays the webhooks and calls the proxy the way n8n's credential would, with a
fake key in x-api-key. Everything the run writes goes to a temporary folder: the real holdout,
seal and measurements/ are never touched (the holdout here is synthetic, with its own seal).

It covers the two things the unit tests do not: a holdout run marks its folder (run.json,
blind, complete false) before the first case is sent, and the spending limit stops the run
between cases, leaving run.json with complete false.
"""

import contextlib
import hashlib
import io
import json
import os
import pathlib
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
import mock_llm  # noqa: E402
import run as R  # noqa: E402

MODEL = "model-e2e"
FAKE_KEY = "-".join(["sk", "ant", "e2e", secrets.token_hex(16)])  # made at run time (check_leaks)
TOKEN = "token-" + secrets.token_hex(8)
# Every model call the fake n8n makes has the same body, so every call costs the same.
CALL_BODY = {"model": MODEL, "max_tokens": 50, "system": 'Categories "appointment", "complaint", "fallback".',
             "messages": [{"role": "user", "content": "Hola, quiero cita el jueves"}]}
FIELDS = {"customer_name": None, "requested_date": None, "service": None}


def cost_of_one_call(price_per_mtok):
    _, text = mock_llm.answer_text(CALL_BODY)
    tokens = mock_llm.approx_tokens(json.dumps(CALL_BODY, ensure_ascii=False)) + mock_llm.approx_tokens(text)
    return tokens * price_per_mtok / 1_000_000


def classify_row(i):
    return {"id": "hold-%03d" % i, "split": "holdout", "lang": "es",
            "expected": {"kind": "classify", "label": "appointment", "failure_code": None, "fields": dict(FIELDS),
                         "pii": []},
            "request": {"message_id": "m-hold-%03d" % i, "channel": "email",
                        "received_at": "2026-12-08T10:00:00-06:00", "text": "Mensaje sintetico numero %d" % i}}


def fault_row(i):
    return {"id": "hold-%03d" % i, "split": "holdout", "lang": "es", "inject": "model_timeout",
            "expected": {"kind": "failure", "label": None, "failure_code": "MODEL_TIMEOUT", "fields": dict(FIELDS),
                         "pii": []},
            "request": {"message_id": "m-hold-%03d" % i, "channel": "email",
                        "received_at": "2026-12-08T10:00:00-06:00", "text": "Mensaje con falla %d" % i}}


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FakeN8n:
    """The webhooks run.py calls. Each accepted message makes one model call through the proxy."""

    def __init__(self, proxy_url, measurements):
        self.proxy_url, self.measurements = proxy_url, measurements
        self.rows = []
        self.first_case_saw = None  # the run.json files present when the first dataset case arrived
        self.model_statuses = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def reply(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.headers.get("X-Inbox-Token") != TOKEN:
                    return self.reply(403, {"message": "Authorization data is wrong!"})
                if self.path.startswith("/webhook/inbox-triage/export"):
                    prefix = self.path.split("prefix=", 1)[1]
                    rows = [r for r in outer.rows if r["message_id"].startswith(prefix)]
                    return self.reply(200, {"inbox_triage": rows, "inbox_errors": [], "alerts": [], "outbox": []})
                return self.reply(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                if self.headers.get("X-Inbox-Token") != TOKEN:
                    return self.reply(403, {"message": "Authorization data is wrong!"})
                if self.path == "/webhook/inbox-triage/setup":
                    return self.reply(200, {"ok": True})
                if self.path == "/webhook/inbox-triage/approve":
                    return self.reply(404, {"status": "error", "message_id": body.get("message_id"),
                                            "error_code": "NOT_FOUND"})
                if self.path != "/webhook/inbox-triage":
                    return self.reply(404, {})
                mid = body["message_id"]
                if "-m-hold-" in mid and outer.first_case_saw is None:
                    outer.first_case_saw = [json.loads(p.read_text(encoding="utf-8"))
                                            for p in outer.measurements.glob("*/run.json")]
                req = urllib.request.Request(outer.proxy_url + "/v1/messages", data=json.dumps(CALL_BODY).encode(),
                                             method="POST", headers={"Content-Type": "application/json",
                                                                     "x-api-key": FAKE_KEY,
                                                                     "anthropic-version": "2023-06-01"})
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        status = resp.status
                except urllib.error.HTTPError as exc:
                    status = exc.code
                outer.model_statuses.append(status)
                if status != 200:
                    return self.reply(502, {"status": "error", "message_id": mid, "error_code": "MODEL_UNAVAILABLE"})
                outer.rows.append({"message_id": mid, "label": "appointment", "reply_status": "none",
                                   "model": MODEL})
                return self.reply(200, {"status": "triaged", "message_id": mid, "label": "appointment",
                                        "fields": dict(FIELDS), "alert": False, "reply_status": "none",
                                        "duplicate": False})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LiveRunEndToEndTest(unittest.TestCase):
    PRICE = 1000.0  # USD per million tokens, input and output alike: a call costs a few cents

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        data = self.tmp / "data"
        data.mkdir()
        self.measurements = self.tmp / "measurements"
        self.measurements.mkdir()
        # rows 1, 3, 4, 5 call the model; row 2 is a model fault, which a live run does not send
        rows = [classify_row(1), fault_row(2), classify_row(3), classify_row(4), classify_row(5)]
        holdout = data / "holdout.jsonl"
        holdout.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8",
                           newline="\n")
        seal = data / "HOLDOUT.sha256"
        seal.write_text(hashlib.sha256(holdout.read_bytes()).hexdigest() + "  holdout.jsonl\n", encoding="ascii")
        prices = self.tmp / "prices.json"
        prices.write_text(json.dumps({"models": {MODEL: {
            "input_usd_per_mtok": self.PRICE, "output_usd_per_mtok": self.PRICE,
            "source_url": "https://example.com/pricing", "checked_on": "2026-12-06"}}}), encoding="utf-8")
        token_file = self.tmp / "token.txt"
        token_file.write_text(TOKEN, encoding="utf-8")

        self.mock = mock_llm.make_server(port=0)
        threading.Thread(target=self.mock.serve_forever, daemon=True).start()
        self.proxy_url = "http://127.0.0.1:%d" % free_port()
        self.n8n = FakeN8n(self.proxy_url, self.measurements)

        self.call_cost = cost_of_one_call(self.PRICE)
        # preflight + case 1 = 2 calls (below the limit); case 3 = 3 calls (at or above it): the
        # harness must stop before case 4.
        self.max_usd = 2.5 * self.call_cost
        self.argv = ["--split", "holdout", "--mode", "live", "--model", MODEL, "--max-usd", repr(self.max_usd),
                     "--label", "e2e", "--base-url", self.n8n.url, "--proxy-url", self.proxy_url,
                     "--prices", str(prices), "--token-file", str(token_file), "--activation-wait", "10"]
        env = {k: v for k, v in os.environ.items() if k != "INBOX_TRIAGE_TOKEN"}
        self.patches = contextlib.ExitStack()
        for target, value in (("ROOT", self.tmp), ("MEASUREMENTS", self.measurements),
                              ("SPLIT_FILES", {"dev": data / "dev.jsonl", "holdout": holdout}),
                              ("SEAL_FILE", seal), ("SETTLE_TIMEOUT", 5),
                              ("PROXY_UPSTREAM", "http://127.0.0.1:%d" % self.mock.server_address[1]),
                              ("git_commit", lambda: {"commit": "e2e0000", "workflows_or_eval_dirty": False})):
            self.patches.enter_context(mock.patch.object(R, target, value))
        self.patches.enter_context(mock.patch.dict(os.environ, env, clear=True))
        self.patches.enter_context(mock.patch.dict(R.N8N_HEADERS, {}, clear=True))

    def tearDown(self):
        self.patches.close()
        self.n8n.close()
        self.mock.shutdown()
        self.mock.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = R.main(self.argv)
        return code, out.getvalue(), err.getvalue()

    def test_blind_holdout_run_is_marked_first_and_stopped_by_the_limit(self):
        code, out, err = self.run_main()
        self.assertEqual(code, 1, out + err)

        # run.json existed, blind and incomplete, when the first dataset case reached n8n
        [stub] = self.n8n.first_case_saw
        self.assertIs(stub["blind"], True)
        self.assertIs(stub["complete"], False)
        self.assertEqual(stub["model_key"], MODEL)

        # the limit stopped the run between cases: preflight, case 1 and case 3 called the model
        self.assertEqual(self.n8n.model_statuses, [200, 200, 200])
        self.assertIn("stopped before case 4 of 5: spending limit", out)
        [folder] = [p for p in self.measurements.iterdir() if p.is_dir()]
        meta = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        self.assertIs(meta["complete"], False)
        self.assertIs(meta["blind"], True)
        self.assertEqual(meta["cases_sent"], 3)
        self.assertEqual(meta["max_usd"], self.max_usd)
        self.assertEqual(meta["model_ids_at_the_api"], [MODEL])
        metrics = json.loads((folder / "metrics.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(metrics["budget"]["spent_usd"], 3 * self.call_cost, places=6)
        self.assertTrue(any(g.startswith("run stopped before the end") for g in metrics["gates_failed"]))
        self.assertEqual(metrics["failures"]["not_run"], 1)  # the model fault in row 2
        self.assertEqual(metrics["lost"]["lost"], [])

        # the folder counts as this model's blind run, so the next one is post-fix
        self.assertEqual(R.prior_blind_runs("holdout", "live", MODEL, self.measurements), [folder.name])
        # holdout: no per-case lines on the terminal
        self.assertNotIn("hold-001", out)
        # the key reached the mock through the proxy but was written nowhere
        written = "".join(p.read_text(encoding="utf-8") for p in folder.iterdir())
        self.assertNotIn(FAKE_KEY, written + out + err)
        self.assertNotIn("x-api-key", written.lower())

    def test_the_proxy_port_is_released_after_the_run(self):
        self.run_main()
        port = int(self.proxy_url.rsplit(":", 1)[1])
        with socket.socket() as sock:
            if os.name != "nt":
                # Linux keeps a closed connection's port in TIME_WAIT; SO_REUSEADDR allows that rebind
                # (the proxy sets it too there) but still fails while a socket listens on the port.
                # On Windows the option would let two sockets share the port, so it stays off.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", port))  # would raise if the in-process proxy were still bound


if __name__ == "__main__":
    unittest.main()
