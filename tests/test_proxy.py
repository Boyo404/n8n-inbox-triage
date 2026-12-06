"""Tests for eval/proxy.py. A fake upstream on 127.0.0.1 stands in for api.anthropic.com; no network."""

import contextlib
import io
import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
import proxy as P  # noqa: E402

# Fake key, made at run time from parts so that no key-shaped string sits in the source
# (scripts/check_leaks.py would flag it, and rightly so).
SENTINEL_KEY = "-".join(["sk", "ant", "test", secrets.token_hex(16)])
PRICES = {
    "model-priced": {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 5.0,
                     "source_url": "https://example.com/pricing", "checked_on": "2026-12-06"},
    "model-no-source": {"input_usd_per_mtok": 1.0, "output_usd_per_mtok": 5.0,
                        "source_url": None, "checked_on": "2026-12-06"},
    "model-null": {"input_usd_per_mtok": None, "output_usd_per_mtok": None,
                   "source_url": None, "checked_on": None},
}
CLASSIFY_SYSTEM = 'Categories "appointment", "complaint", "fallback".'


class FakeUpstream:
    """Answers /v1/messages like the API and remembers the headers it received."""

    def __init__(self, mode="json", usage=None, status=200, answer_model=None):
        self.mode, self.status, self.answer_model = mode, status, answer_model
        self.usage = usage or {"input_tokens": 1000, "output_tokens": 200}
        self.received = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.received.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                data = b'{"data": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.received.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": raw})
                model = outer.answer_model or json.loads(raw).get("model")
                if outer.status != 200:
                    data, ctype = b'{"type":"error","error":{"type":"overloaded_error"}}', "application/json"
                    status = outer.status
                elif outer.mode == "sse":
                    events = [{"type": "message_start", "message": {"model": model, "usage": {
                                  "input_tokens": outer.usage["input_tokens"], "output_tokens": 1}}},
                              {"type": "content_block_delta", "delta": {"text": "hola"}},
                              {"type": "message_delta", "usage": {"output_tokens": outer.usage["output_tokens"]}}]
                    data = "".join("event: x\ndata: %s\n\n" % json.dumps(e) for e in events).encode()
                    ctype, status = "text/event-stream", 200
                elif outer.mode == "no_usage":
                    data, ctype, status = b'{"content": []}', "application/json", 200
                else:
                    data = json.dumps({"model": model, "content": [{"type": "text", "text": "ok"}],
                                       "usage": outer.usage}).encode()
                    ctype, status = "application/json", 200
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("request-id", "req_fake")
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class ProxyCase(unittest.TestCase):
    upstream_mode = "json"
    upstream_status = 200
    answer_model = None

    def setUp(self):
        self.upstream = FakeUpstream(self.upstream_mode, status=self.upstream_status,
                                     answer_model=self.answer_model)
        self.tmp = tempfile.mkdtemp()
        self.log_path = os.path.join(self.tmp, "calls.jsonl")
        self.proxy = P.make_server(0.009, PRICES, port=0, upstream=self.upstream.url, log_path=self.log_path)
        self.url = "http://127.0.0.1:%d" % self.proxy.server_address[1]
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.out, self.err = io.StringIO(), io.StringIO()
        self._redirects = contextlib.ExitStack()
        self._redirects.enter_context(contextlib.redirect_stdout(self.out))
        self._redirects.enter_context(contextlib.redirect_stderr(self.err))

    def tearDown(self):
        self._redirects.close()
        self.proxy.shutdown()
        self.proxy.server_close()
        self.upstream.close()
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def post(self, model="model-priced", text="hola, quiero cita"):
        body = {"model": model, "max_tokens": 50, "system": CLASSIFY_SYSTEM,
                "messages": [{"role": "user", "content": text}]}
        req = urllib.request.Request(self.url + "/v1/messages", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "x-api-key": SENTINEL_KEY,
                                              "anthropic-version": "2023-06-01", "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"null") if self.upstream_mode != "sse" else None
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def calls(self):
        with urllib.request.urlopen(self.url + "/_control/calls?since=0", timeout=5) as resp:
            return json.loads(resp.read())["calls"]

    def everything_written(self):
        log = ""
        if os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as fh:
                log = fh.read()
        return log + json.dumps(self.calls()) + self.out.getvalue() + self.err.getvalue()


class ForwardingTest(ProxyCase):
    def test_key_reaches_upstream_but_is_never_written(self):
        status, payload = self.post()
        self.assertEqual(status, 200)
        self.assertEqual(payload["usage"], {"input_tokens": 1000, "output_tokens": 200})
        sent = self.upstream.received[-1]["headers"]
        self.assertEqual(sent.get("x-api-key"), SENTINEL_KEY)  # passed through
        self.assertEqual(sent.get("anthropic-version"), "2023-06-01")
        self.assertEqual(sent.get("accept-encoding"), "identity")  # never a compressed answer
        written = self.everything_written()
        self.assertNotIn(SENTINEL_KEY, written)
        for header in ("x-api-key", "anthropic-version", "Accept-Encoding", "Content-Type", "request-id"):
            self.assertNotIn(header.lower(), written.lower())

    def test_logs_request_body_and_usage(self):
        self.post(text="me cobraron de mas")
        [call] = self.calls()
        self.assertEqual(call["body"]["messages"][0]["content"], "me cobraron de mas")
        self.assertEqual(call["usage"], {"input_tokens": 1000, "output_tokens": 200})
        self.assertEqual(call["kind"], "classify")
        self.assertEqual(call["status"], 200)
        self.assertAlmostEqual(call["cost_usd"], (1000 * 1.0 + 200 * 5.0) / 1e6)
        self.assertEqual(set(call), {"ts", "kind", "model", "body", "status", "response_model", "usage",
                                     "cost_usd", "spent_usd", "n"})

    def test_models_list_is_forwarded_and_not_logged(self):
        req = urllib.request.Request(self.url + "/v1/models", headers={"x-api-key": SENTINEL_KEY})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(self.calls(), [])
        self.assertNotIn(SENTINEL_KEY, self.everything_written())

    def test_unknown_path_is_not_forwarded(self):
        req = urllib.request.Request(self.url + "/v1/complete", data=b"{}", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(self.upstream.received, [])


class LimitTest(ProxyCase):
    def test_refuses_once_the_limit_is_reached_without_forwarding(self):
        # limit 0.009 USD; each call costs 0.002 USD, so the fifth call passes it and the sixth is refused
        for _ in range(5):
            self.assertEqual(self.post()[0], 200)
        status, payload = self.post()
        self.assertEqual(status, 400)
        self.assertIn("spending limit", payload["error"]["message"])
        self.assertEqual(len(self.upstream.received), 5)
        self.assertEqual(self.calls()[-1]["refused"][:14], "spending limit")
        self.assertAlmostEqual(self.proxy.state.health()["spent_usd"], 0.01)

    def test_refuses_models_without_a_complete_price(self):
        for model in ("model-null", "model-no-source", "model-missing", None):
            with self.subTest(model=model):
                status, payload = self.post(model=model)
                self.assertEqual(status, 400)
                self.assertIn("no complete price", payload["error"]["message"])
        self.assertEqual(self.upstream.received, [])


class StreamTest(ProxyCase):
    upstream_mode = "sse"

    def test_usage_is_read_from_the_stream(self):
        self.post()
        [call] = self.calls()
        self.assertEqual(call["usage"]["input_tokens"], 1000)
        self.assertEqual(call["usage"]["output_tokens"], 200)
        self.assertEqual(call["response_model"], "model-priced")


class NoUsageTest(ProxyCase):
    upstream_mode = "no_usage"

    def test_unreadable_usage_blocks_further_calls(self):
        self.assertEqual(self.post()[0], 200)
        status, payload = self.post()
        self.assertEqual(status, 400)
        self.assertIn("no readable usage", payload["error"]["message"])
        self.assertEqual(len(self.upstream.received), 1)


class OtherAnswerModelTest(ProxyCase):
    """The API may answer with an id that is not in prices.json (a snapshot with another format)."""
    answer_model = "model-priced-v2-unlisted"

    def test_cost_falls_back_to_the_price_of_the_model_asked_for(self):
        for _ in range(5):
            self.assertEqual(self.post()[0], 200)
        first = self.calls()[0]
        self.assertEqual(first["response_model"], "model-priced-v2-unlisted")
        self.assertAlmostEqual(first["cost_usd"], 0.002)
        self.assertEqual(self.post()[0], 400)  # the limit still holds
        self.assertEqual(len(self.upstream.received), 5)


class UnpricedAnswerTest(ProxyCase):
    """If an answer with usage still cannot be priced, the proxy stops forwarding (fail closed)."""

    def test_unpriced_answer_blocks_further_calls(self):
        real = P.cost_usd
        P.cost_usd = lambda usage, entry: None
        try:
            self.assertEqual(self.post()[0], 200)
        finally:
            P.cost_usd = real
        status, payload = self.post()
        self.assertEqual(status, 400)
        self.assertIn("could not be priced", payload["error"]["message"])
        self.assertEqual(len(self.upstream.received), 1)


class UpstreamErrorTest(ProxyCase):
    upstream_status = 529

    def test_error_answers_pass_through_with_no_cost(self):
        status, _ = self.post()
        self.assertEqual(status, 529)
        [call] = self.calls()
        self.assertEqual(call["status"], 529)
        self.assertIsNone(call["usage"])
        self.assertIsNone(call["cost_usd"])


class PricesTest(unittest.TestCase):
    def test_price_for(self):
        self.assertIsNotNone(P.price_for("model-priced", PRICES))
        self.assertIsNotNone(P.price_for("model-priced-20251001", PRICES))  # dated snapshot
        self.assertIsNone(P.price_for("model-priced-x", PRICES))
        self.assertIsNone(P.price_for("model-no-source", PRICES))
        self.assertIsNone(P.price_for("model-null", PRICES))
        self.assertIsNone(P.price_for(None, PRICES))

    def test_cost(self):
        entry = PRICES["model-priced"]
        self.assertAlmostEqual(P.cost_usd({"input_tokens": 2_000_000, "output_tokens": 100_000}, entry), 2.5)
        self.assertIsNone(P.cost_usd(None, entry))
        self.assertIsNone(P.cost_usd({"input_tokens": 1}, None))

    def test_repo_prices_have_no_invented_numbers(self):
        # Every number in eval/prices.json must come with its source and date.
        for model, entry in P.load_prices().items():
            with self.subTest(model=model):
                has_number = any(entry.get(k) is not None for k in ("input_usd_per_mtok", "output_usd_per_mtok"))
                if has_number:
                    self.assertTrue(entry.get("source_url") and entry.get("checked_on"))


class UpstreamCheckTest(unittest.TestCase):
    def test_only_anthropic_or_loopback(self):
        self.assertTrue(P.check_upstream("https://api.anthropic.com"))
        self.assertTrue(P.check_upstream("http://127.0.0.1:9000"))
        for url in ("http://api.anthropic.com", "https://api.anthropic.com.evil.test",
                    "https://example.com", "http://10.0.0.5:80", "http://127.0.0.1:9000/v1"):
            with self.subTest(url=url):
                self.assertFalse(P.check_upstream(url))
                with self.assertRaises(ValueError):
                    P.State(1.0, PRICES, upstream=url)

    def test_limit_is_mandatory(self):
        for value in (None, 0, -1, float("nan"), float("inf"), float("-inf"), "1", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                P.State(value, PRICES)

    def test_a_bad_limit_or_upstream_never_opens_the_port(self):
        cases = [("nan", {"max_usd": float("nan")}), ("zero", {"max_usd": 0}),
                 ("upstream", {"max_usd": 1.0, "upstream": "https://example.com"})]
        for name, kwargs in cases:
            with self.subTest(name=name):
                with mock.patch.object(P, "Server") as server_class, self.assertRaises(ValueError):
                    P.make_server(prices=PRICES, port=0, **kwargs)
                server_class.assert_not_called()

    def test_command_line_refuses_a_limit_that_is_not_a_finite_positive_number(self):
        for value in ("nan", "inf", "-inf", "0", "-1"):
            with self.subTest(value=value):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                    code = P.main(["--max-usd=" + value, "--port", "0"])
                self.assertEqual(code, 2)
                self.assertIn("max_usd", err.getvalue())

    def test_a_port_in_use_is_not_shared(self):
        # On Windows two sockets that both set SO_REUSEADDR can bind the same port; n8n's calls (and
        # the key) could then reach whichever process answers. The other socket here sets it too.
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            other.bind(("127.0.0.1", 0))
            other.listen(1)
            port = other.getsockname()[1]
            server = None
            try:
                with self.assertRaises(OSError):
                    server = P.make_server(1.0, PRICES, port=port)
            finally:
                if server:
                    server.server_close()

    @unittest.skipUnless(hasattr(socket, "SO_EXCLUSIVEADDRUSE"), "Windows only")
    def test_nobody_else_can_bind_the_proxy_port(self):
        server = P.make_server(1.0, PRICES, port=0)
        try:
            with socket.socket() as other:
                other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    other.bind(("127.0.0.1", server.server_address[1]))
        finally:
            server.server_close()

    def test_listens_on_loopback_only(self):
        with self.assertRaises(ValueError):
            P.make_server(1.0, PRICES, host="0.0.0.0", port=0)


if __name__ == "__main__":
    unittest.main()
