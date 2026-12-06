"""check_leaks.py: pinned test data inside exported workflows counts as a finding (synthetic files only)."""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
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


def rmtree(path):
    """git marks its object files read-only; Windows will not delete them until that is cleared."""
    def clear_and_retry(func, target, _exc):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    shutil.rmtree(path, onerror=clear_and_retry)


@unittest.skipUnless(shutil.which("git"), "git is needed")
class TreeFilesTest(unittest.TestCase):
    """In a repository the tree scan reads what git tracks or does not ignore, never what it excludes."""

    TERM = "zzprivadotermino"  # made-up private term, so no real one is written here

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.write_files(self.root)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        with open(os.path.join(self.root, ".git", "info", "exclude"), "a", encoding="utf-8") as fh:
            fh.write("\nLOCAL.md\n")
        with open(os.path.join(self.root, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write("ignored/\n")
        subprocess.run(["git", "-C", self.root, "add", "tracked.txt"], check=True)
        self.terms = C.term_patterns([self.TERM])

    def write_files(self, root):
        os.makedirs(os.path.join(root, "ignored"))
        os.makedirs(os.path.join(root, "sub dir"))
        for rel in ("LOCAL.md", "ignored/notes.txt", "sub dir/nuevo ñ.txt", "tracked.txt"):
            with open(os.path.join(root, *rel.split("/")), "w", encoding="utf-8") as fh:
                fh.write("line with %s\n" % self.TERM)

    def tearDown(self):
        rmtree(self.root)

    def where(self, root=None):
        return sorted(w for w, kind, _ in C.scan_tree(root or self.root, self.terms) if kind == "private term")

    def test_excluded_and_ignored_files_do_not_count(self):
        self.assertEqual(self.where(), ["sub dir/nuevo ñ.txt:1", "tracked.txt:1"])

    def test_a_tracked_file_deleted_from_the_tree_is_skipped(self):
        os.remove(os.path.join(self.root, "tracked.txt"))
        self.assertEqual(self.where(), ["sub dir/nuevo ñ.txt:1"])

    def test_outside_a_repository_every_file_counts(self):
        plain = tempfile.mkdtemp()
        try:
            self.write_files(plain)
            self.assertIsNone(C.tree_files(plain))
            self.assertEqual(len(self.where(plain)), 4)
        finally:
            rmtree(plain)

    def test_main_says_how_the_tree_was_listed(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = C.main(["--root", self.root, "--no-history"])
        self.assertIn("git ls-files", out.getvalue())
        self.assertEqual(code, 0)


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
