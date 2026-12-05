"""The custom Guardrails patterns, read from the workflow file and run with Python's re.

SPEC 6.1: MX_PHONE must match general Mexican 10-digit formats, not only the
dataset's fictional 000 prefix. These numbers are made up for the test and use
ordinary digits on purpose.
"""

import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def custom_patterns():
    with open(os.path.join(ROOT, "workflows", "inbox-triage.json"), encoding="utf-8") as fh:
        wf = json.load(fh)
    node = next(n for n in wf["nodes"] if n["name"] == "Mask PII")
    out = {}
    for item in node["parameters"]["guardrails"]["customRegex"]["regex"]:
        m = re.fullmatch(r"/(.*)/([a-z]*)", item["value"])
        out[item["name"]] = re.compile(m.group(1))  # JS and Python agree on this subset
    return out, node["parameters"]["guardrails"]["pii"]["value"]["entities"]


class MaskingPatternsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.patterns, cls.entities = custom_patterns()

    def masked(self, name, text):
        return self.patterns[name].sub("<X>", text)

    def test_mx_phone_general_formats(self):
        for number in ["55 1234 5678", "+52 55 1234 5678", "(55) 1234-5678", "55.1234.5678", "5512345678",
                       "222 123 4567", "(222) 123-4567", "+52 1 222 123 4567", "+522221234567",
                       # pairs of digits, as people dictate them (revisor-codigo, finding 82)
                       "222 000 01 37", "55 00 00 01 42", "55 0000 01 42", "+52 55 12 34 56 78",
                       "(222) 123 45 67", "55-12-34-56-78",
                       # old national prefixes 044/045 (mobile) and 01 (long distance)
                       "044-55-1234-5678", "01-55-1234-5678", "045 55 1234 5678"]:
            with self.subTest(number=number):
                self.assertEqual(self.masked("MX_PHONE", "llámame al %s porfa" % number), "llámame al <X> porfa")

    def test_two_numbers_joined(self):
        # the second number must be masked whole, not left readable
        for text, want in (("55 1234 5678/55 8765 4321", "<X>/<X>"),
                           ("55 1234 5678-55 00 00 01 42", "<X>-<X>"),
                           ("222 123 4567.55 1234 5678", "<X>.<X>")):
            with self.subTest(text=text):
                self.assertEqual(self.masked("MX_PHONE", text), want)

    def test_phone_right_after_a_date(self):
        for text, want in (("el 2026-12-09 55 1234 5678", "el 2026-12-09 <X>"),
                           ("tel 55 1234 5678 el 2026-12-09", "tel <X> el 2026-12-09"),
                           ("15.01.2027 222 123 4567", "15.01.2027 <X>"),
                           ("el 31.12.2026 55 1234 5678", "el 31.12.2026 <X>"),
                           ("el 2026-12-09/55 1234 5678", "el 2026-12-09/<X>")):
            with self.subTest(text=text):
                self.assertEqual(self.masked("MX_PHONE", text), want)

    def test_mx_phone_leaves_dates_prices_and_times(self):
        for text in ["el 2026-12-09 a las 10:30", "cuesta 1,400 MXN", "folio 12345", "el 15/01/2027",
                     "del 12 al 15 de enero", "a las 10 30 o 11 15", "2026 12 09",
                     # a date followed by an hour (revisor-codigo, finding 45)
                     "el 2026-12-09 10 am", "2026-12-09 10:30", "el 15.01.2027 10 hrs", "el 15-01-2027 11"]:
            with self.subTest(text=text):
                self.assertEqual(self.masked("MX_PHONE", text), text)

    def test_phone_local(self):
        self.assertEqual(self.masked("PHONE_LOCAL", "call 555-0123 or 555.0177"), "call <X> or <X>")
        self.assertEqual(self.masked("PHONE_LOCAL", "or text 5550147 please"), "or text <X> please")
        for text in ["el 2026-12-09", "a las 10:30", "1,400 MXN", "folio 12345", "costs 1,800.00"]:
            with self.subTest(text=text):
                self.assertEqual(self.masked("PHONE_LOCAL", text), text)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_same_results_in_javascript(self):
        """n8n runs these patterns in JavaScript; Python's re must agree on every sample."""
        samples = ["llámame al 222 000 01 37", "55 0000 01 42", "+52 55 12 34 56 78", "5550147", "555-0123",
                   "el 2026-12-09 a las 10:30", "cuesta 1,400 MXN", "2026 12 09", "folio 12345",
                   "el 2026-12-09 10 am", "el 15.01.2027 10 hrs", "tel 55 1234 5678 el 2026-12-09",
                   "el 2026-12-09 55 1234 5678", "044-55-1234-5678", "55 1234 5678/55 8765 4321",
                   "55 1234 5678-55 00 00 01 42"]
        script = (
            "const wf=require(process.argv[1]);const n=wf.nodes.find(x=>x.name==='Mask PII');const out={};"
            r"for(const r of n.parameters.guardrails.customRegex.regex){const m=r.value.match(/^\/(.*?)\/([gimusy]*)$/);"
            "const re=new RegExp(m[1],m[2]);out[r.name]=JSON.parse(process.argv[2]).map(t=>t.replace(re,'<X>'));}"
            "console.log(JSON.stringify(out));")
        path = os.path.join(ROOT, "workflows", "inbox-triage.json")
        res = subprocess.run(["node", "-e", script, path, json.dumps(samples)], capture_output=True, text=True,
                             encoding="utf-8", check=True)
        js = json.loads(res.stdout)
        for name, rx in self.patterns.items():
            self.assertEqual(js[name], [rx.sub("<X>", t) for t in samples], name)

    def test_built_in_entities_and_date_time_off(self):
        self.assertEqual(sorted(self.entities), ["CREDIT_CARD", "EMAIL_ADDRESS", "PHONE_NUMBER"])
        self.assertNotIn("DATE_TIME", self.entities)


if __name__ == "__main__":
    unittest.main()
