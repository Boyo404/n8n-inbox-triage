"""Logging proxy between n8n and the Anthropic API, for live runs (SPEC section 11.2).

    python eval/proxy.py --max-usd 0.50 [--port 8098] [--log calls.jsonl]

n8n's Anthropic credential points its Base URL here; the proxy forwards each call to
https://api.anthropic.com and keeps, per call, the request body, the `usage` block of the answer,
the status and the cost. It never keeps or prints a header, so the API key (which n8n sends as
the `x-api-key` header) is only ever passed through, never written anywhere.

Standard library only. It listens on 127.0.0.1 and forwards to api.anthropic.com and nowhere else
(a 127.0.0.1 upstream is accepted for the tests).

Spending limit. Every call is priced with eval/prices.json. The proxy refuses (400, not forwarded):
  - a model whose price is missing, or has no source URL or date (it could not be capped);
  - any call once the money spent reaches --max-usd;
  - any call after an answer whose `usage` could not be read, or that could not be priced.
An answer is priced with the entry of the model id it reports, or else with the entry of the
model id that was asked for (which was checked before forwarding).
A 400 is not retried by n8n, so the message ends as a logged MODEL_UNAVAILABLE error, and
eval/run.py stops the run. Calls already in flight when the limit is reached still finish, so the
overshoot is at most the calls of one message.

Endpoints
  POST /v1/messages        forwarded and logged
  GET  /v1/models          forwarded, not logged (the credential test calls it)
  GET  /_control/calls     logged calls; ?since=N returns calls N, N+1, ... (same as the mock)
  GET  /_control/health    {"ok", "upstream", "max_usd", "spent_usd", "blocked"}
"""

import argparse
import datetime as dt
import http.client
import json
import math
import os
import pathlib
import socket
import ssl
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from mock_llm import call_kind, split_messages  # noqa: E402

ANTHROPIC = "https://api.anthropic.com"
DEFAULT_PRICES = pathlib.Path(__file__).resolve().parent / "prices.json"
UPSTREAM_TIMEOUT = 120  # seconds; the workflow itself gives up at 60 s
# Never forwarded upstream: hop-by-hop headers, and the ones the proxy sets itself.
DROP_REQUEST = {"connection", "keep-alive", "proxy-authorization", "proxy-connection", "te", "trailer",
                "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"}
DROP_RESPONSE = {"connection", "keep-alive", "transfer-encoding", "content-length", "content-encoding",
                 "trailer", "upgrade"}


# --------------------------------------------------------------------------
# Prices and cost (also used by eval/run.py)
# --------------------------------------------------------------------------

def load_prices(path=None):
    with open(path or DEFAULT_PRICES, encoding="utf-8") as fh:
        return json.load(fh).get("models", {})


def price_for(model, prices):
    """The price entry for a model id, or None if it is missing or incomplete.

    An exact key wins; otherwise a dated snapshot (`<key>-YYYYMMDD`) uses its alias's entry.
    Complete means both prices are numbers and the source URL and the date checked are filled in.
    """
    if not model:
        return None
    entry = prices.get(model)
    if entry is None:
        for key, value in prices.items():
            rest = model[len(key):]
            if model.startswith(key + "-") and rest[1:].isdigit():
                entry = value
                break
    if not entry:
        return None
    numbers = all(isinstance(entry.get(k), (int, float)) and not isinstance(entry.get(k), bool)
                  and entry.get(k) >= 0 for k in ("input_usd_per_mtok", "output_usd_per_mtok"))
    return entry if numbers and entry.get("source_url") and entry.get("checked_on") else None


def cost_usd(usage, entry):
    """USD for one call (SPEC 11.3): input tokens x input price + output tokens x output price.

    Prompt caching is not configured in the workflow; if cache tokens ever appear they are counted
    at the input price and run.py flags them, because their own prices are not in prices.json.
    """
    if not usage or not entry:
        return None
    tokens_in = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                     "cache_read_input_tokens"))
    tokens_out = int(usage.get("output_tokens") or 0)
    return (tokens_in * entry["input_usd_per_mtok"] + tokens_out * entry["output_usd_per_mtok"]) / 1_000_000


def usage_from_answer(content_type, raw):
    """(usage dict, response model) from a JSON answer or an SSE stream; (None, None) if unreadable."""
    text = raw.decode("utf-8", errors="replace")
    if "text/event-stream" in (content_type or ""):
        usage, model = {}, None
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            if event.get("type") == "message_start":
                message = event.get("message") or {}
                model = message.get("model")
                usage.update(message.get("usage") or {})
            elif event.get("type") == "message_delta":
                usage.update(event.get("usage") or {})
        return (usage or None), model
    try:
        payload = json.loads(text)
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    return payload.get("usage"), payload.get("model")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def valid_limit(value):
    """True for a spending limit that can stop a run: a finite number above 0 (not nan, not inf)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def is_loopback_url(url):
    """True for http://127.0.0.1:<port> or http://localhost:<port>, with an exact host, no user
    info (`@`) and a port from 1024 to 65535. Used for every local address that the key or the
    webhook token may be sent to."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:  # a port that is not a number, or above 65535
        return False
    return (parsed.scheme == "http" and "@" not in parsed.netloc and "\\" not in parsed.netloc
            and parsed.hostname in ("127.0.0.1", "localhost") and port is not None and 1024 <= port <= 65535)


def check_upstream(url):
    """Only the real API, or 127.0.0.1 for the tests: the key must not reach any other host."""
    parsed = urlparse(url)
    if url.rstrip("/") == ANTHROPIC:
        return True
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost") and parsed.path in ("", "/")


class State:
    def __init__(self, max_usd, prices, upstream=ANTHROPIC, log_path=None):
        if not valid_limit(max_usd):
            raise ValueError("max_usd must be a finite number above 0")
        if not check_upstream(upstream):
            raise ValueError("upstream must be %s (or 127.0.0.1 in tests)" % ANTHROPIC)
        self.lock = threading.Lock()
        self.max_usd = float(max_usd)
        self.prices = prices
        self.upstream = upstream.rstrip("/")
        self.log_path = log_path
        self.spent = 0.0
        self.blocked = None
        self.calls = []

    def admit(self, model):
        """None if the call may go upstream, else the reason it is refused."""
        with self.lock:
            if self.blocked:
                return self.blocked
            if price_for(model, self.prices) is None:
                return "no complete price for model %r in eval/prices.json" % (model,)
            if self.spent >= self.max_usd:
                return "spending limit reached: %.4f of %.4f USD" % (self.spent, self.max_usd)
        return None

    def log(self, record):
        with self.lock:
            if record.get("cost_usd"):
                self.spent += record["cost_usd"]
            record["spent_usd"] = round(self.spent, 6)
            record["n"] = len(self.calls)
            self.calls.append(record)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def block(self, reason):
        with self.lock:
            self.blocked = self.blocked or reason

    def health(self):
        with self.lock:
            return {"ok": True, "upstream": self.upstream, "max_usd": self.max_usd,
                    "spent_usd": round(self.spent, 6), "blocked": self.blocked, "calls": len(self.calls)}


def calls_since(state, since):
    with state.lock:
        start = max(0, min(int(since), len(state.calls)))
        calls = list(state.calls[start:])
    return {"calls": calls, "next": start + len(calls)}


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

def forward(state, method, path, headers, raw):
    """(status, response headers, body bytes) from the upstream API."""
    up = urlparse(state.upstream)
    if up.scheme == "https":
        conn = http.client.HTTPSConnection(up.hostname, up.port or 443, timeout=UPSTREAM_TIMEOUT,
                                           context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(up.hostname, up.port or 80, timeout=UPSTREAM_TIMEOUT)
    out = {k: v for k, v in headers.items() if k.lower() not in DROP_REQUEST}
    out["Accept-Encoding"] = "identity"  # a compressed answer would hide `usage`
    try:
        conn.request(method, path, body=raw, headers=out)
        resp = conn.getresponse()
        return resp.status, resp.getheaders(), resp.read()
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "inbox-triage-proxy/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet: request lines and errors could carry details
        pass

    @property
    def state(self):
        return self.server.state

    def _send(self, status, data, content_type="application/json", extra=()):
        self.send_response(status)
        for name, value in extra:
            if name.lower() not in DROP_RESPONSE and name.lower() != "content-type":
                self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status, obj):
        self._send(status, json.dumps(obj).encode("utf-8"))

    def _refuse(self, message):
        self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error",
                                                         "message": "proxy: " + message}})

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/_control/calls":
            since = int((parse_qs(url.query).get("since") or ["0"])[0])
            return self._send_json(200, calls_since(self.state, since))
        if url.path == "/_control/health":
            return self._send_json(200, self.state.health())
        if url.path == "/v1/models":
            try:
                status, headers, data = forward(self.state, "GET", self.path, dict(self.headers), None)
            except (OSError, http.client.HTTPException) as exc:
                return self._send_json(502, {"type": "error", "error": {"type": "api_error",
                                                                        "message": "proxy: " + type(exc).__name__}})
            return self._send(status, data, dict(headers).get("Content-Type", "application/json"), headers)
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if url.path != "/v1/messages":
            return self._send_json(404, {"error": "not found"})
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._refuse("body is not JSON")
        if not isinstance(body, dict):
            return self._refuse("body is not a JSON object")
        system, user = split_messages(body)
        record = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "kind": call_kind(system, user),
                  "model": body.get("model"), "body": body}
        refused = self.state.admit(body.get("model"))
        if refused:
            record.update(status=400, refused=refused, usage=None, cost_usd=None)
            self.state.log(record)
            return self._refuse(refused)
        try:
            status, headers, data = forward(self.state, "POST", self.path, dict(self.headers), raw)
        except (OSError, http.client.HTTPException) as exc:
            record.update(status=502, upstream_error=type(exc).__name__, usage=None, cost_usd=None)
            self.state.log(record)
            return self._send_json(502, {"type": "error", "error": {"type": "api_error",
                                                                    "message": "proxy: upstream " + type(exc).__name__}})
        content_type = dict((k.lower(), v) for k, v in headers).get("content-type", "application/json")
        usage, response_model = (None, None)
        if status == 200:
            usage, response_model = usage_from_answer(content_type, data)
            if usage is None:
                self.state.block("an answer had no readable usage block, so spending cannot be tracked")
        # The answer's id may be one prices.json does not list; the model asked for was priced in admit().
        entry = price_for(response_model, self.state.prices) or price_for(body.get("model"), self.state.prices)
        cost = cost_usd(usage, entry)
        if usage is not None and cost is None:  # fail closed: a call that cannot be priced cannot be capped
            self.state.block("an answer could not be priced, so spending cannot be tracked")
        record.update(status=status, response_model=response_model, usage=usage, cost_usd=cost)
        self.state.log(record)
        return self._send(status, data, content_type, headers)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, SO_REUSEADDR lets two sockets share a port, so another process could take n8n's
    # calls (and the key). There the proxy never shares its port: no SO_REUSEADDR, and
    # SO_EXCLUSIVEADDRUSE, so nobody can bind it while it runs. A busy port is an OSError. On
    # POSIX SO_REUSEADDR only allows a rebind during TIME_WAIT, so it stays on (quick reruns).
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):  # no traceback: it could quote request data
        print("proxy: error handling a request (%s)" % sys.exc_info()[0].__name__, file=sys.stderr)


def make_server(max_usd, prices, host="127.0.0.1", port=8098, upstream=ANTHROPIC, log_path=None):
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("the proxy listens on 127.0.0.1 only")
    state = State(max_usd, prices, upstream, log_path)  # validates the limit and upstream before the port opens
    server = Server((host, port), Handler)
    server.state = state
    return server


def main(argv=None):
    ap = argparse.ArgumentParser(description="Logging proxy to the Anthropic API for live runs.")
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--max-usd", type=float, required=True, help="refuse calls once this much is spent")
    ap.add_argument("--prices", default=str(DEFAULT_PRICES))
    ap.add_argument("--log", help="append every call to this JSONL file (request bodies and usage only)")
    args = ap.parse_args(argv)
    try:
        server = make_server(args.max_usd, load_prices(args.prices), port=args.port, log_path=args.log)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print("proxy listening on http://127.0.0.1:%d, forwarding to %s, limit %.2f USD"
          % (args.port, ANTHROPIC, args.max_usd), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
