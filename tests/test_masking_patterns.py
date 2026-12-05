"""The custom Guardrails patterns, read from the workflow file and run with Python's re.

SPEC 6.1: MX_PHONE must match general Mexican 10-digit formats, not only the
dataset's fictional 000 prefix. These numbers are made up for the test and use
ordinary digits on purpose.
"""

import json
import os
import re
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
                       "222 123 4567", "(222) 123-4567", "+52 1 222 123 4567", "+522221234567"]:
            with self.subTest(number=number):
                self.assertEqual(self.masked("MX_PHONE", "llámame al %s porfa" % number), "llámame al <X> porfa")

    def test_mx_phone_leaves_dates_prices_and_times(self):
        for text in ["el 2026-12-09 a las 10:30", "cuesta 1,400 MXN", "folio 12345", "el 15/01/2027"]:
            with self.subTest(text=text):
                self.assertEqual(self.masked("MX_PHONE", text), text)

    def test_phone_local(self):
        self.assertEqual(self.masked("PHONE_LOCAL", "call 555-0123 or 555.0177"), "call <X> or <X>")
        for text in ["el 2026-12-09", "a las 10:30", "1,400 MXN", "folio 12345"]:
            with self.subTest(text=text):
                self.assertEqual(self.masked("PHONE_LOCAL", text), text)

    def test_built_in_entities_and_date_time_off(self):
        self.assertEqual(sorted(self.entities), ["CREDIT_CARD", "EMAIL_ADDRESS", "PHONE_NUMBER"])
        self.assertNotIn("DATE_TIME", self.entities)


if __name__ == "__main__":
    unittest.main()
