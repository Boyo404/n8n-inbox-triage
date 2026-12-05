"""Local stand-in for the Anthropic Messages API, for mock runs and CI.

    python eval/mock_llm.py [--host 127.0.0.1] [--port 8099] [--log calls.jsonl]

Standard library only. It never calls the network.

Endpoints
  POST /v1/messages        Anthropic Messages format (plain JSON or SSE stream)
  GET  /v1/models          a short fixed model list (the credential test calls it)
  POST /_control/fault     {"mode": "timeout" | "unavailable" | "bad_output" | null}
  POST /_control/reset     fault back to null; releases any request held by "timeout"
  GET  /_control/calls     logged calls; ?since=N returns calls N, N+1, ...
  GET  /_control/health    {"ok": true}

Fault modes (SPEC section 11.2)
  timeout      holds the request up to 300 s (released early by /_control/reset,
               and then answered with a 500, so a late answer can never succeed)
  unavailable  answers 529 overloaded_error to every call
  bad_output   answers 200 with text that is not JSON
  rejected     answers 400 invalid_request_error to every call. n8n does not retry 4xx
               answers (STATUS_NO_RETRY), so this reaches the node's error output.
  no_category      classifier calls mark no category and not the fallback (valid JSON)
  two_categories   classifier calls mark complaint and appointment (valid JSON)
                   Other calls answer normally in these two modes. They check how the
                   workflow handles answers a real model can give.

In normal mode the answers come from the deterministic rules in `rules`
below. They look only at the text the workflow sends to the model and never
open the dataset. They were written from data/LABELING_GUIDE.md after the
author had seen the first five labeled development rows; two keywords taken
from one of those rows were removed, and no rule was tuned on run results. They exist so the workflow can run end to
end without a real model; the accuracy they reach means nothing about Claude.

Every request body is logged (never the headers, so never the API key). The
harness checks those bodies for personal data that should have been masked.
"""

import argparse
import datetime as dt
import json
import re
import sys
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MOCK_MODELS = ["claude-haiku-4-5", "claude-sonnet-4-5"]
TIMEOUT_HOLD_SECONDS = 300
FAULT_MODES = (None, "timeout", "unavailable", "bad_output", "no_category", "two_categories", "rejected")
BAD_OUTPUT_TEXT = "Sure! Here is my answer, but it is not JSON at all."

LABELS = ("appointment", "pricing", "complaint", "spam", "other")
SERVICES = (
    "haircut", "hair_color", "highlights", "blowout", "keratin_treatment", "manicure",
    "pedicure", "gel_nails", "eyebrow_wax", "facial", "makeup", "other_service",
)


# --------------------------------------------------------------------------
# Rules (pure functions, unit-tested without network)
# --------------------------------------------------------------------------

def fold(text):
    """Lower case without accents, for keyword matching."""
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn").lower()


def _any(folded, words):
    return any(re.search(r"(?<![a-z0-9])" + w + r"(?![a-z0-9])", folded) for w in words)


# Vocabulary taken from the label definitions in LABELING_GUIDE.md section 4.
SPAM_WORDS = [
    r"seo", r"marketing", r"posicionamiento", r"seguidores", r"followers", r"wholesale", r"mayoreo",
    r"proveedor(es)?", r"distribuidor(a|es)?", r"supplier", r"crypto", r"cripto", r"bitcoin",
    r"you (have )?won", r"ganaste", r"ganador(a)?", r"premio", r"prize", r"winner", r"lottery",
    r"click (here|the link)", r"haz clic", r"da clic", r"verify your account", r"verifica tu cuenta",
    r"free demo", r"demo gratis", r"our (software|platform|agency|services)", r"nuestra (agencia|plataforma)",
    r"inversion", r"investment", r"reenvia(lo)?", r"forward this", r"cadena",
    r"https?://\S+", r"unsubscribe", r"limited offer", r"oferta exclusiva para tu negocio",
]
COMPLAINT_WORDS = [
    r"me quedo", r"me quedaron", r"quedo (mal|horrible|disparejo)", r"disparej[oa]s?",
    r"me cobraron", r"cobro doble", r"cobraron (dos veces|doble)", r"charged (me )?twice", r"double charged",
    r"overcharged", r"reembolso", r"devolucion", r"refund", r"queja", r"complaint", r"complain",
    r"decepcionad[oa]", r"disappointed", r"inconforme", r"molest[oa]", r"upset", r"unhappy", r"not happy",
    r"no me gusto", r"didn'?t like", r"horrible", r"terrible", r"awful", r"pesim[oa]", r"fatal",
    r"brusc[oa]", r"grosera?o?", r"rude", r"maltrato", r"me quemo", r"me quemaron", r"burn(ed|t)",
    r"irritacion", r"reaccion alergica", r"allergic reaction", r"rash", r"ronchas",
    r"arruin\w*", r"ruin(ed)?", r"se (me )?(cayo|cayeron|despego|despegaron|borro|destino)",
    r"faded", r"chipped", r"uneven", r"damaged", r"danad[oa]", r"maltratad[oa]",
    r"espere (mas de|una hora|\d+)", r"waited (for )?(over|more than|an hour|\d+)",
    r"me dejaron esperando", r"kept me waiting", r"nadie me atendio", r"no one (helped|attended)",
    r"fix (it|this|my)", r"redo",
]
APPOINTMENT_WORDS = [
    r"cita", r"citas", r"agendar", r"agenda(r)?me", r"reservar", r"reservacion", r"apartar", r"espacio",
    r"lugar", r"disponibilidad", r"disponible", r"hay (lugar|espacio|chance)", r"tienen (lugar|espacio|chance)",
    r"puedo ir", r"pueden atenderme", r"me pueden atender", r"book(ing)?", r"appointment", r"appt",
    r"slot", r"spot", r"available", r"availability", r"opening", r"can i come", r"come in",
    r"cancel\w*", r"reprogram\w*", r"reagend\w*", r"mover mi cita", r"cambiar mi cita", r"reschedul\w*",
    r"voy tarde", r"llego tarde", r"llegare tarde", r"voy a llegar tarde", r"running late", r"be late",
    r"min(utos|s)? tarde", r"min(ute)?s? late", r"confirm\w*",
]
PRICING_WORDS = [
    r"cuanto (cuesta|cuestan|sale|salen|cobran|es|seria)", r"cuanto", r"precio(s)?", r"costo(s)?", r"cuesta",
    r"tarifa(s)?", r"how much", r"price(s)?", r"pricing", r"cost(s)?", r"rate(s)?", r"promo(cion|ciones|tion|tions)?",
    r"descuento(s)?", r"discount(s)?", r"paquete(s)?", r"package(s)?", r"anticipo", r"deposit(o)?",
    r"gift card(s)?", r"tarjeta(s)? de regalo", r"certificado(s)? de regalo",
]


def classify(text):
    """Return one label using the guide's precedence: spam, complaint, appointment, pricing, other."""
    folded = fold(text)
    if _any(folded, SPAM_WORDS):
        return "spam"
    if _any(folded, COMPLAINT_WORDS):
        return "complaint"
    if _any(folded, APPOINTMENT_WORDS):
        return "appointment"
    if _any(folded, PRICING_WORDS):
        return "pricing"
    return "other"


# Service vocabulary from LABELING_GUIDE.md section 1 (order of the catalog).
SERVICE_WORDS = [
    ("keratin_treatment", [r"keratina", r"alaciado", r"keratin", r"smoothing treatment"]),
    ("highlights", [r"luces", r"mechas", r"balayage", r"babylights", r"highlights"]),
    ("hair_color", [r"tinte", r"retoque de raiz", r"root touch-?up", r"dye", r"color"]),
    ("blowout", [r"brushing", r"secado", r"peinado con secadora", r"blow-?dry", r"blowout"]),
    ("gel_nails", [r"unas de gel", r"acrilico(s)?", r"gel polish", r"gel manicure", r"gel"]),
    ("manicure", [r"manicure", r"manicura", r"manos", r"unas de manos"]),
    ("pedicure", [r"pedicure", r"pedicura", r"pies", r"pedi"]),
    ("eyebrow_wax", [r"depilacion de cejas?", r"cejas con cera", r"brow wax", r"cejas?", r"eyebrows?"]),
    ("facial", [r"limpieza facial", r"skin ?care treatment", r"facial"]),
    ("makeup", [r"maquillaje( social)?", r"make-?up"]),
    ("haircut", [r"corte( de cabello| de pelo)?", r"cortar(me)? el (pelo|cabello)", r"trim", r"haircut",
                 r"bangs", r"fleco"]),
    ("other_service", [r"masaje(s)?", r"massage", r"extensiones de pestanas", r"lash extensions?",
                       r"pestanas", r"lashes", r"tatuaje", r"tattoo", r"trasplante", r"transplant",
                       r"depilacion laser", r"laser"]),
]


def extract_service(text):
    """First service mentioned in the text, by position."""
    folded = fold(text)
    best = None
    for service, words in SERVICE_WORDS:
        for w in words:
            m = re.search(r"(?<![a-z0-9])" + w + r"(?![a-z0-9])", folded)
            if m and (best is None or m.start() < best[0]):
                best = (m.start(), service)
    return best[1] if best else None


NAME_WORD = r"[A-ZÁÉÍÓÚÑ][a-záéíóúñü]+"
NAME_RX = [
    # The trigger phrase ignores case ("Soy", "soy"); the name itself must be capitalized.
    re.compile(r"\b(?i:soy|me llamo|mi nombre es|de parte de|my name is|this is)\s+"
               r"(?:(?:la |el )?(?:Sra\.?|Sr\.?|Srta\.?|Dr\.?|Dra\.?|Mrs\.?|Mr\.?|Ms\.?)\s+)?"
               r"(" + NAME_WORD + r"(?:\s+" + NAME_WORD + r"){0,2})"),
    re.compile(r"\b(?i:i'?m|i am)\s+(" + NAME_WORD + r"(?:\s+" + NAME_WORD + r"){1,2})"),
    re.compile(r"(?:Saludos|Gracias|Atte\.?|Atentamente|Thanks|Thank you|Regards|Best|Cheers)[,!.]?\s*[\n,-]\s*"
               r"(" + NAME_WORD + r"(?:\s+" + NAME_WORD + r"){0,2})\s*\.?\s*$"),
]
NOT_NAMES = {"Hola", "Buenas", "Buenos", "Hello", "Hi", "Hey", "Gracias", "Thanks", "Estudio", "Nebula",
             "Nébula", "Running", "Interested", "Writing", "Looking", "Calling", "Lunes", "Martes",
             "Miercoles", "Miércoles", "Jueves", "Viernes", "Sabado", "Sábado", "Domingo", "Monday",
             "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"}


def extract_name(text):
    for rx in NAME_RX:
        m = rx.search(text or "")
        if m:
            words = m.group(1).split()
            if words and words[0] not in NOT_NAMES:
                return " ".join(words)
    return None


WEEKDAYS = {
    0: ["lunes", "monday", "mon"], 1: ["martes", "tuesday", "tue", "tues"],
    2: ["miercoles", "wednesday", "wed"], 3: ["jueves", "thursday", "thu", "thurs"],
    4: ["viernes", "friday", "fri"], 5: ["sabado", "saturday", "sat"], 6: ["domingo", "sunday", "sun"],
}
MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
    "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7, "august": 8,
    "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "sept": 9,
    "oct": 10, "nov": 11, "dec": 12,
}
VAGUE = [r"next week", r"la proxima semana", r"la semana que entra", r"this weekend", r"el fin de semana",
         r"este fin", r"finales de mes", r"end of the month", r"principios de", r"cualquier dia",
         r"any day", r"sometime"]
PAST_MARKERS = [r"fui", r"vine", r"estuve", r"me atendieron", r"last (visit|time|week)", r"i was there",
                r"i came in", r"i went", r"el pasado", r"la semana pasada", r"ayer", r"yesterday"]
SPANISH_HINTS = [r"hola", r"quiero", r"quisiera", r"para", r"tienen", r"cuanto", r"gracias", r"buen[oa]s?",
                 r"por favor", r"cita", r"manana", r"el", r"la", r"de", r"que", r"mi", r"es", r"con"]
ENGLISH_HINTS = [r"hi", r"hello", r"the", r"my", r"is", r"for", r"can", r"you", r"please", r"thanks",
                 r"want", r"would", r"to", r"and", r"i"]


def looks_spanish(text):
    folded = fold(text)
    es = sum(len(re.findall(r"(?<![a-z])" + w + r"(?![a-z])", folded)) for w in SPANISH_HINTS)
    en = sum(len(re.findall(r"(?<![a-z])" + w + r"(?![a-z])", folded)) for w in ENGLISH_HINTS)
    return es >= en


def _valid(y, m, d):
    try:
        return dt.date(y, m, d)
    except ValueError:
        return None


def _next_on_or_after(received, month, day):
    for year in (received.year, received.year + 1):
        cand = _valid(year, month, day)
        if cand and cand >= received:
            return cand
    return None


def extract_date(text, received):
    """Requested visit date per LABELING_GUIDE.md section 6, or None."""
    if received is None:
        return None
    folded = fold(text)
    if _any(folded, VAGUE) or _any(folded, PAST_MARKERS):
        return None
    found = []
    for m in re.finditer(r"\b(\d{4})-(\d{2})-(\d{2})\b", folded):
        d = _valid(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            found.append(d)
    month_names = "|".join(sorted(MONTHS, key=len, reverse=True))
    for m in re.finditer(r"\b(\d{1,2})\s+de\s+(" + month_names + r")\b(?:\s+(?:de|del)\s+(\d{4}))?", folded):
        day, month = int(m.group(1)), MONTHS[m.group(2)]
        d = _valid(int(m.group(3)), month, day) if m.group(3) else _next_on_or_after(received, month, day)
        if d:
            found.append(d)
    for m in re.finditer(r"\b(" + month_names + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", folded):
        month, day = MONTHS[m.group(1)], int(m.group(2))
        d = _valid(int(m.group(3)), month, day) if m.group(3) else _next_on_or_after(received, month, day)
        if d:
            found.append(d)
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b", folded):
        a, b = int(m.group(1)), int(m.group(2))
        if a <= 12 and b <= 12:
            return None
        if looks_spanish(text):
            day, month = a, b
        else:
            month, day = a, b
        d = _valid(int(m.group(3)), month, day) if m.group(3) else _next_on_or_after(received, month, day)
        if d:
            found.append(d)
    if re.search(r"pasado manana|day after tomorrow", folded):
        found.append(received + dt.timedelta(days=2))
    elif re.search(r"(?<!la )(?<!por la )(?<!en la )\bmanana\b|\btomorrow\b", folded):
        found.append(received + dt.timedelta(days=1))
    if re.search(r"\bhoy\b|\btoday\b|\btonight\b", folded):
        found.append(received)
    weekdays_hit = set()
    for wd, words in WEEKDAYS.items():
        if _any(folded, words):
            weekdays_hit.add(wd)
    for wd in weekdays_hit:
        delta = (wd - received.weekday()) % 7 or 7
        found.append(received + dt.timedelta(days=delta))
    unique = sorted(set(found))
    if len(unique) != 1:
        return None
    return unique[0].isoformat()


HEADER_DATE_RX = re.compile(r"Local date received:\s*(\d{4}-\d{2}-\d{2})")


def split_extractor_input(text):
    """The workflow sends 'Local date received: YYYY-MM-DD (...)' and then the message."""
    m = HEADER_DATE_RX.search(text or "")
    received = dt.date.fromisoformat(m.group(1)) if m else None
    body = text.split("Message:", 1)[1] if "Message:" in (text or "") else (text or "")
    return received, body.strip()


def extract(text):
    received, body = split_extractor_input(text)
    return {
        "customer_name": extract_name(body),
        "requested_date": extract_date(body, received),
        "service": extract_service(body),
    }


DRAFT_PARAGRAPHS = {
    "es": {
        "appointment": "Con gusto revisamos la agenda para la fecha y el servicio que nos indicas.",
        "pricing": "Te compartimos la información de precios del servicio que nos preguntas.",
        "complaint": "Lamentamos mucho lo que nos cuentas y queremos entender bien qué pasó.",
        "other": "Gracias por tu mensaje; lo revisamos para darte la información que necesitas.",
    },
    "en": {
        "appointment": "We are happy to check the schedule for the date and service you mention.",
        "pricing": "Here is the price information for the service you asked about.",
        "complaint": "We are very sorry to hear about your experience and want to understand what happened.",
        "other": "Thank you for your message; we are looking into it to get you the information you need.",
    },
}
DRAFT_RX = re.compile(r"label:\s*(\w+).*?language:\s*(es|en)", re.S | re.I)


def draft(user_text):
    m = DRAFT_RX.search(user_text or "")
    label, lang = (m.group(1).lower(), m.group(2).lower()) if m else ("other", "es")
    return DRAFT_PARAGRAPHS.get(lang, DRAFT_PARAGRAPHS["es"]).get(label, DRAFT_PARAGRAPHS[lang]["other"])


# --------------------------------------------------------------------------
# Request parsing
# --------------------------------------------------------------------------

def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def split_messages(body):
    """(system text, last user text) of an Anthropic Messages request body."""
    system = _content_text(body.get("system", ""))
    user = ""
    for msg in body.get("messages", []):
        if msg.get("role") == "user":
            user = _content_text(msg.get("content", ""))
        elif msg.get("role") == "system":
            system += "\n" + _content_text(msg.get("content", ""))
    return system, user


def call_kind(system, user):
    """Which node is calling: classify, extract, draft or fix (output-fixing parser)."""
    blob = system + "\n" + user
    if "did not satisfy the constraints" in blob or ("Completion:" in blob and "Instructions:" in blob):
        return "fix"
    if '"appointment"' in blob and '"complaint"' in blob and '"fallback"' in blob:
        return "classify"
    if '"customer_name"' in blob and '"requested_date"' in blob:
        return "extract"
    if "reply paragraph" in blob.lower():
        return "draft"
    return "unknown"


def answer_text(body):
    system, user = split_messages(body)
    kind = call_kind(system, user)
    if kind == "classify":
        label = classify(user)
        out = {name: name == label for name in LABELS}
        out["fallback"] = False
        return kind, "```json\n" + json.dumps(out) + "\n```"
    if kind == "extract":
        return kind, "```json\n" + json.dumps(extract(user), ensure_ascii=False) + "\n```"
    if kind == "draft":
        return kind, draft(user)
    if kind == "fix":
        blob = system + "\n" + user
        if '"customer_name"' in blob:
            fixed = {"customer_name": None, "requested_date": None, "service": None}
        else:
            fixed = {name: name == "other" for name in LABELS}
            fixed["fallback"] = False
        return kind, "```json\n" + json.dumps(fixed) + "\n```"
    return kind, "OK"


def approx_tokens(text):
    return max(1, len(text) // 4)


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------

class State:
    def __init__(self, log_path=None):
        self.lock = threading.Lock()
        self.mode = None
        self.release = threading.Event()
        self.calls = []
        self.log_path = log_path

    def set_mode(self, mode):
        with self.lock:
            self.mode = mode
            self.release.set()
            self.release = threading.Event()

    def log(self, record):
        with self.lock:
            record["n"] = len(self.calls)
            self.calls.append(record)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def calls_since(state, since):
    """Logged calls from index `since` on; `next` is the index the next call will get."""
    with state.lock:
        start = max(0, min(int(since), len(state.calls)))
        calls = list(state.calls[start:])
    return {"calls": calls, "next": start + len(calls)}


def handle_messages(state, body, hold_seconds=None):
    """(HTTP status, JSON payload) for one POST /v1/messages, honouring the current fault mode."""
    if body is None:
        return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "body is not JSON"}}
    with state.lock:
        mode, release = state.mode, state.release
    system, user = split_messages(body)
    record = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "kind": call_kind(system, user),
              "fault": mode, "model": body.get("model"), "body": body}
    if mode == "timeout":
        state.log(record)
        release.wait(TIMEOUT_HOLD_SECONDS if hold_seconds is None else hold_seconds)
        return 500, {"type": "error", "error": {"type": "api_error", "message": "mock: held request released"}}
    if mode == "unavailable":
        state.log(record)
        return 529, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    if mode == "rejected":
        state.log(record)
        return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": "mock: request rejected"}}
    if mode == "bad_output":
        text = BAD_OUTPUT_TEXT
    elif mode in ("no_category", "two_categories") and record["kind"] == "classify":
        out = {name: mode == "two_categories" and name in ("complaint", "appointment") for name in LABELS}
        out["fallback"] = False
        text = "```json\n" + json.dumps(out) + "\n```"
    else:
        _, text = answer_text(body)
    usage = {"input_tokens": approx_tokens(json.dumps(body, ensure_ascii=False)),
             "output_tokens": approx_tokens(text)}
    record["usage"] = usage
    state.log(record)
    return 200, {
        "id": "msg_mock_%d" % int(time.time() * 1000), "type": "message", "role": "assistant",
        "model": body.get("model") or MOCK_MODELS[0], "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn", "stop_sequence": None, "usage": usage,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "mock-llm/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # quiet: the call log is the record
        pass

    @property
    def state(self):
        return self.server.state

    def _send_json(self, status, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return None

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/v1/models":
            data = [{"type": "model", "id": m, "display_name": m + " (mock)", "created_at": "2025-01-01T00:00:00Z"}
                    for m in MOCK_MODELS]
            return self._send_json(200, {"data": data, "has_more": False, "first_id": MOCK_MODELS[0],
                                         "last_id": MOCK_MODELS[-1]})
        if url.path == "/_control/calls":
            since = int((parse_qs(url.query).get("since") or ["0"])[0])
            return self._send_json(200, calls_since(self.state, since))
        if url.path == "/_control/health":
            return self._send_json(200, {"ok": True, "mode": self.state.mode})
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        body = self._read_json()
        if url.path == "/_control/fault":
            mode = (body or {}).get("mode")
            if mode not in FAULT_MODES:
                return self._send_json(400, {"error": "mode must be one of %s" % (FAULT_MODES,)})
            self.state.set_mode(mode)
            return self._send_json(200, {"mode": mode})
        if url.path == "/_control/reset":
            self.state.set_mode(None)
            return self._send_json(200, {"mode": None})
        if url.path != "/v1/messages":
            return self._send_json(404, {"error": "not found"})
        status, payload = handle_messages(self.state, body)
        if status == 200 and body.get("stream"):
            return self._send_stream(payload["id"], payload["model"], payload["content"][0]["text"],
                                     payload["usage"])
        return self._send_json(status, payload)

    def _send_stream(self, msg_id, model, text, usage):
        events = [
            ("message_start", {"type": "message_start", "message": {
                "id": msg_id, "type": "message", "role": "assistant", "model": model, "content": [],
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": usage["input_tokens"], "output_tokens": 0}}}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                     "delta": {"type": "text_delta", "text": text}}),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                               "usage": {"output_tokens": usage["output_tokens"]}}),
            ("message_stop", {"type": "message_stop"}),
        ]
        payload = "".join("event: %s\ndata: %s\n\n" % (name, json.dumps(data)) for name, data in events)
        raw = payload.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def make_server(host="127.0.0.1", port=8099, log_path=None):
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.state = State(log_path)
    return server


def main(argv=None):
    ap = argparse.ArgumentParser(description="Mock Anthropic Messages API for local runs and CI.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--log", help="append every call to this JSONL file")
    args = ap.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("refusing to listen outside this machine: %s" % args.host, file=sys.stderr)
        return 2
    server = make_server(args.host, args.port, args.log)
    print("mock LLM listening on http://%s:%d" % (args.host, args.port), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.state.set_mode(None)
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
