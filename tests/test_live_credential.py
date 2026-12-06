"""Tests for scripts/live_credential.py. n8n is never called: a fake runner stands in for the import."""

import contextlib
import getpass
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import live_credential as L  # noqa: E402

# Made at run time: the scan covers the repo, so a key written in this file would be found there.
SENTINEL_KEY = "sk-ant-test-" + secrets.token_hex(16)


def cred_path_from(cmd):
    return re.search(r"--input=(.+?)'\)", cmd[-1]).group(1)


class LiveCredentialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data_dir = os.path.join(self.tmp, "data")
        self.temp_dir = os.path.join(self.tmp, "temp")
        os.makedirs(self.data_dir)
        os.makedirs(self.temp_dir)
        self.env = {"ANTHROPIC_API_KEY": SENTINEL_KEY, "PATH": os.environ.get("PATH", ""),
                    "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
        self.seen = {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def args(self, *extra):
        return ["--data-dir", self.data_dir, "--temp-dir", self.temp_dir, "--port", "5699", *extra]

    def call(self, argv, runner=None, env=None, scopes=lambda name: []):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = L.main(argv, environ=self.env if env is None else env, runner=runner or self.ok_runner,
                          scopes=scopes)
        return code, out.getvalue(), err.getvalue()

    def ok_runner(self, cmd, env):
        path = cred_path_from(cmd)
        self.seen["path"] = path
        self.seen["cmd"] = cmd
        self.seen["env"] = env
        with open(path, encoding="utf-8") as fh:
            self.seen["content"] = json.load(fh)
        if os.name == "nt":
            self.seen["acl"] = subprocess.run(["icacls", path], capture_output=True, text=True).stdout
        return 0, "Successfully imported 1 credential."

    def test_imports_through_a_temp_file_that_is_deleted(self):
        code, out, err = self.call(self.args("--proxy-url", "http://127.0.0.1:8098"))
        self.assertEqual(code, 0, err)
        [cred] = self.seen["content"]
        self.assertEqual(cred["id"], "inboxTriageLlm01")
        self.assertEqual(cred["type"], "anthropicApi")
        self.assertEqual(cred["data"], {"apiKey": SENTINEL_KEY, "url": "http://127.0.0.1:8098"})
        self.assertTrue(self.seen["path"].startswith(self.temp_dir))
        self.assertFalse(os.path.exists(self.seen["path"]))
        self.assertEqual(os.listdir(self.temp_dir), [])
        # the key is in neither the command line nor the child's environment nor the output
        self.assertNotIn(SENTINEL_KEY, " ".join(self.seen["cmd"]))
        self.assertNotIn("ANTHROPIC_API_KEY", self.seen["env"])
        self.assertNotIn(SENTINEL_KEY, json.dumps(self.seen["env"]))
        self.assertNotIn(SENTINEL_KEY, out + err)
        self.assertIn("import:credentials", self.seen["cmd"][-1])
        self.assertIn("key in clear: 0 of", out)

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_temp_file_is_restricted_to_the_user(self):
        self.call(self.args())
        acl = self.seen["acl"]
        self.assertIn(getpass.getuser().lower(), acl.lower())
        for group in ("BUILTIN\\Users", "Everyone", "Todos", "Usuarios", "Authenticated Users"):
            self.assertNotIn(group.lower(), acl.lower())
        self.assertEqual(len([line for line in acl.splitlines() if ":(" in line]), 1)

    def test_file_is_deleted_when_the_import_raises(self):
        def boom(cmd, env):
            self.seen["path"] = cred_path_from(cmd)
            raise RuntimeError("import crashed")
        with self.assertRaises(RuntimeError):
            self.call(self.args(), runner=boom)
        self.assertFalse(os.path.exists(self.seen["path"]))
        self.assertEqual(os.listdir(self.temp_dir), [])

    def test_failed_import_is_reported_and_file_deleted(self):
        code, out, err = self.call(self.args(), runner=lambda cmd, env: (1, "error"))
        self.assertEqual(code, 1)
        self.assertEqual(os.listdir(self.temp_dir), [])

    def test_a_file_that_cannot_be_deleted_is_reported_and_the_next_run_deletes_it(self):
        with mock.patch.object(L.pathlib.Path, "unlink", side_effect=PermissionError("in use")):
            code, out, err = self.call(self.args())  # must not raise
        self.assertEqual(code, 1)
        self.assertIn("could not be deleted", err)
        self.assertNotIn("Traceback", out + err)
        self.assertNotIn(SENTINEL_KEY, out + err)
        [left] = os.listdir(self.temp_dir)
        self.assertTrue(left.startswith("cred-live-"))
        code, out, err = self.call(self.args())
        self.assertEqual(code, 0, err)
        self.assertIn("left by an earlier run: 1 deleted, 0 could not be deleted", out)
        self.assertEqual(os.listdir(self.temp_dir), [])

    def test_a_refused_run_still_deletes_leftovers(self):
        left = os.path.join(self.temp_dir, "cred-live-old.json")
        with open(left, "w", encoding="utf-8") as fh:
            fh.write(SENTINEL_KEY)
        code, out, err = self.call(self.args(), env={"PATH": ""}, runner=self.fail_runner)
        self.assertEqual(code, 2)
        self.assertIn("is not set", err)
        self.assertEqual(os.listdir(self.temp_dir), [])

    def test_the_warning_is_shown_when_the_import_raises_too(self):
        def boom(cmd, env):
            raise RuntimeError("import crashed")
        err = io.StringIO()
        with mock.patch.object(L.pathlib.Path, "unlink", side_effect=PermissionError("in use")):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                with self.assertRaises(RuntimeError):
                    L.main(self.args(), environ=self.env, runner=boom, scopes=lambda name: [])
        self.assertIn("could not be deleted", err.getvalue())

    @unittest.skipUnless(os.name == "nt", "Windows refuses to delete a file that is open")
    def test_a_file_held_open_by_another_handle(self):
        held = []

        def holding_runner(cmd, env):
            held.append(open(cred_path_from(cmd), encoding="utf-8"))
            return 0, "Successfully imported 1 credential."
        try:
            code, out, err = self.call(self.args(), runner=holding_runner)
        finally:
            for fh in held:
                fh.close()
        self.assertEqual(code, 1)
        self.assertIn("could not be deleted", err)
        code, out, err = self.call(self.args())
        self.assertEqual(code, 0, err)
        self.assertEqual(os.listdir(self.temp_dir), [])

    def test_leftovers_that_still_cannot_be_deleted_fail_the_scan(self):
        left = os.path.join(self.temp_dir, "cred-live-old.json")
        with open(left, "w", encoding="utf-8") as fh:
            fh.write(SENTINEL_KEY)
        real_remove = L.remove_file
        with mock.patch.object(L, "remove_file", side_effect=lambda p: False if p.name == "cred-live-old.json"
                               else real_remove(p)):
            code, out, err = self.call(self.args())
        self.assertEqual(code, 1)
        self.assertIn("0 deleted, 1 could not be deleted", out)
        self.assertIn("key in clear: 1 of", out)
        self.assertNotIn(SENTINEL_KEY, out + err)

    def test_n8n_output_is_redacted(self):
        code, out, err = self.call(self.args(), runner=lambda cmd, env: (1, "bad input near %s" % SENTINEL_KEY))
        self.assertNotIn(SENTINEL_KEY, out + err)
        self.assertIn("bad input near ***", out)

    def test_a_copy_of_the_key_in_the_data_folder_fails_the_run(self):
        with open(os.path.join(self.data_dir, "n8nEventLog.log"), "w", encoding="utf-16-le") as fh:
            fh.write("header x-api-key: %s" % SENTINEL_KEY)
        code, out, err = self.call(self.args())
        self.assertEqual(code, 1)
        self.assertIn("key in clear: 1 of", out)
        self.assertIn("n8nEventLog.log", err)
        self.assertNotIn(SENTINEL_KEY, out + err)

    def test_n8n_encryption_key_file_is_not_opened(self):
        # ENTORNO.md: .n8n/config holds n8n's encryption key and is never opened. A copy of the
        # sentinel placed there must not be found, because the file is not read at all.
        os.makedirs(os.path.join(self.data_dir, ".n8n"))
        with open(os.path.join(self.data_dir, ".n8n", "config"), "w", encoding="utf-8") as fh:
            fh.write(SENTINEL_KEY)
        code, out, err = self.call(self.args())
        self.assertEqual(code, 0, err)
        self.assertIn("key in clear: 0 of", out)

    def test_warns_when_the_key_is_stored_at_user_level(self):
        asked = []
        code, out, err = self.call(self.args(), scopes=lambda name: asked.append(name) or ["user"])
        self.assertEqual(code, 0, err)
        self.assertEqual(asked, ["ANTHROPIC_API_KEY"])
        self.assertIn("stored at user level", err)
        self.assertNotIn(SENTINEL_KEY, out + err)

    def test_refusals_create_no_file(self):
        cases = [
            (self.args(), {"PATH": ""}, "is not set"),
            (self.args(), {"ANTHROPIC_API_KEY": "   "}, "is not set"),
            (self.args("--proxy-url", "https://api.anthropic.com"), None, "local proxy"),
            (self.args("--proxy-url", "http://10.0.0.2:8098"), None, "local proxy"),
            (["--data-dir", self.data_dir, "--temp-dir", os.path.join(ROOT, "measurements"), "--port", "5699"],
             None, "outside the repo"),
        ]
        for argv, env, reason in cases:
            with self.subTest(reason=reason, argv=argv[-1]):
                code, out, err = self.call(argv, runner=self.fail_runner, env=env)
                self.assertEqual(code, 2)
                self.assertIn(reason, err)
                self.assertEqual(os.listdir(self.temp_dir), [])

    def fail_runner(self, cmd, env):
        raise AssertionError("n8n must not be called")

    def test_refuses_while_n8n_runs(self):
        import socket
        with socket.socket() as srv:
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
            argv = ["--data-dir", self.data_dir, "--temp-dir", self.temp_dir, "--port", str(port)]
            code, _, err = self.call(argv, runner=self.fail_runner)
        self.assertEqual(code, 2)
        self.assertIn("stop n8n", err)


@unittest.skipUnless(os.name == "nt", "Windows registry")
class PersistentScopeTest(unittest.TestCase):
    """persistent_scopes() only checks names, so it is tried with variables whose values are harmless."""

    def test_finds_a_variable_stored_at_user_level(self):
        self.assertIn("user", L.persistent_scopes("TEMP"))  # Windows keeps TEMP in HKCU\Environment

    def test_a_missing_variable_is_not_found(self):
        self.assertEqual(L.persistent_scopes("INBOX_TRIAGE_NO_SUCH_VAR_" + secrets.token_hex(4)), [])

    def test_an_unreadable_key_is_skipped(self):
        keys = (("HKEY_CURRENT_USER", r"Software\inbox-triage-no-such-key-" + secrets.token_hex(4), "user"),)
        self.assertEqual(L.persistent_scopes("TEMP", keys), [])


class IsLocalTest(unittest.TestCase):
    def test_loopback_with_a_normal_port(self):
        for url in ("http://127.0.0.1:8098", "http://localhost:8098", "http://127.0.0.1:8098/", "http://LOCALHOST:8098"):
            with self.subTest(url=url):
                self.assertTrue(L.is_local(url))

    def test_lookalikes_userinfo_and_odd_ports(self):
        for url in ("http://127.0.0.1:8098@evil.test", "http://user@127.0.0.1:8098", "http://127.0.0.1:@evil.test:80",
                    "http://localhost:8098.evil.test", "http://127.0.0.1.evil.test:8098", "http://localhost.evil.test:80",
                    "http://127.0.0.1", "http://127.0.0.1:0", "http://127.0.0.1:80", "http://127.0.0.1:99999",
                    "http://127.0.0.1:x", "https://127.0.0.1:8098", "http://10.0.0.2:8098", "http://[::1]:8098",
                    "http://127.0.0.1:8098\@evil.test", "127.0.0.1:8098", ""):
            with self.subTest(url=url):
                self.assertFalse(L.is_local(url))


class ScanTest(unittest.TestCase):
    def test_skipped_files_are_not_read(self):
        tmp = tempfile.mkdtemp()
        try:
            for name in ("a.txt", "sealed.jsonl"):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    fh.write(SENTINEL_KEY)
            hits, scanned = L.files_containing(SENTINEL_KEY, [tmp], skip=[os.path.join(tmp, "sealed.jsonl")])
            self.assertEqual([h.name for h in hits], ["a.txt"])
            self.assertEqual(scanned, 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_repo_scan_skips_the_holdout(self):
        self.assertIn(L.ROOT / "data" / "holdout.jsonl", L.SKIP_IN_REPO)


if __name__ == "__main__":
    unittest.main()
