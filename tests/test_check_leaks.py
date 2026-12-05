"""check_leaks.py: pinned test data inside exported workflows counts as a finding (synthetic files only)."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import check_leaks as C  # noqa: E402


class PinDataTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "workflows"))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, name, pin):
        with open(os.path.join(self.root, "workflows", name), "w", encoding="utf-8") as fh:
            json.dump({"name": "x", "nodes": [], "connections": {}, "pinData": pin}, fh, indent=2)

    def test_empty_pin_data_is_fine(self):
        self.write("ok.json", {})
        self.assertEqual(C.scan_pindata(self.root), [])

    def test_pinned_items_are_a_finding(self):
        self.write("bad.json", {"Webhook": [{"json": {"body": {"text": "hola"}}}]})
        findings = C.scan_pindata(self.root)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0][1], "pinData")
        self.assertIn("workflows/bad.json", findings[0][0])

    def test_tree_scan_includes_it(self):
        self.write("bad.json", {"Webhook": [{"json": {}}]})
        self.assertTrue(any(kind == "pinData" for _, kind, _ in C.scan_tree(self.root)))

    def test_history_line(self):
        self.assertTrue(C.PINDATA_ADDED.search('+  "pinData": {'))
        self.assertFalse(C.PINDATA_ADDED.search('+  "pinData": {},'))
        self.assertFalse(C.PINDATA_ADDED.search('-  "pinData": {'))

    def test_history_single_line_export(self):
        # n8n can export a whole workflow on one line
        self.assertTrue(C.PINDATA_ADDED.search('+{"name":"x","nodes":[],"pinData":{"Webhook":[{"json":{}}]},"tags":[]}'))
        self.assertTrue(C.PINDATA_ADDED.search('+{"name":"x","pinData": { "Webhook": []}}'))
        self.assertFalse(C.PINDATA_ADDED.search('+{"name":"x","nodes":[],"pinData":{},"tags":[]}'))
        self.assertFalse(C.PINDATA_ADDED.search('+{"name":"x","pinData": { }}'))
        self.assertFalse(C.PINDATA_ADDED.search(' {"name":"x","pinData":{"Webhook":[]}}'))


class PinDataHistoryTest(unittest.TestCase):
    PATCH = [
        "diff --git a/tests/test_x.py b/tests/test_x.py",
        "+++ b/tests/test_x.py",
        "+        self.assertTrue(C.PINDATA_ADDED.search('+  \"pinData\": {'))",
        "diff --git a/workflows/a.json b/workflows/a.json",
        "+++ b/workflows/a.json",
        '+{"name":"a","pinData":{"Webhook":[{"json":{}}]}}',
        "diff --git a/workflows/b.json b/workflows/b.json",
        "+++ b/workflows/b.json",
        '+  "pinData": {},',
    ]

    def test_only_json_files_count(self):
        self.assertEqual(C.pindata_in_patch(self.PATCH), ["workflows/a.json"])


if __name__ == "__main__":
    unittest.main()
