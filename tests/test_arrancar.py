"""arrancar.ps1 only runs the n8n commands this project needs (Windows only; no n8n is started).

Every case here must be refused by the script before it calls n8n, so the test is
fast and never touches a database.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "arrancar.ps1")
POWERSHELL = shutil.which("powershell")


def run(n8n_args, data_dir, cwd=None):
    quoted = ",".join("'%s'" % a.replace("'", "''") for a in n8n_args)
    command = "& '%s' -DataDir '%s' -Port 5699 -N8nArgs @(%s)" % (SCRIPT, data_dir, quoted)
    return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                          capture_output=True, text=True, timeout=60, cwd=cwd)


@unittest.skipUnless(POWERSHELL, "PowerShell is not available")
class ArrancarAllowListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assertRefused(self, n8n_args, data_dir=None, reason="arrancar.ps1:"):
        res = run(n8n_args, data_dir or self.tmp)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn(reason, res.stdout + res.stderr)

    def test_command_outside_the_list(self):
        self.assertRefused(["--version"])

    def test_dangerous_commands(self):
        for args in (["export:credentials"], ["export:entities"], ["user-management:reset"], ["execute", "--id=x"]):
            with self.subTest(args=args):
                self.assertRefused(args)

    def test_decrypted_anywhere(self):
        for args in (["export:workflow", "--all", "--decrypted"], ["export:workflow", "--DECRYPTED=true", "--all"]):
            with self.subTest(args=args):
                self.assertRefused(args)

    # n8n keeps its data in <DataDir>\.n8n, so both the home folder and ~\.n8n must be refused.
    # The command is one the script refuses anyway (--version), so n8n never starts and nothing is
    # created in the home folder; the assertion checks that the folder is the reason given.
    def test_old_n8n_folder(self):
        self.assertRefused(["--version"], data_dir=os.path.join(os.path.expanduser("~"), ".n8n"),
                           reason="-DataDir no puede")

    def test_home_folder(self):
        home = os.path.expanduser("~")
        for data_dir in (home, home + os.sep, home.upper()):
            with self.subTest(data_dir=data_dir):
                self.assertRefused(["--version"], data_dir=data_dir, reason="-DataDir no puede")

    def test_relative_path_from_the_home_folder(self):
        res = run(["--version"], ".", cwd=os.path.expanduser("~"))
        self.assertIn("-DataDir no puede", res.stdout + res.stderr)

    def test_relative_path_after_set_location(self):
        # Inside an open PowerShell session, Set-Location changes the PowerShell location but not the
        # .NET current directory; "." must still resolve to the home folder.
        command = "Set-Location $HOME; & '%s' -DataDir '.' -Port 5699 -N8nArgs @('--version')" % SCRIPT
        res = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                             capture_output=True, text=True, timeout=60, cwd=self.tmp)
        self.assertIn("-DataDir no puede", res.stdout + res.stderr)

    def test_other_folders_are_not_refused_for_the_folder(self):
        res = run(["--version"], self.tmp)
        self.assertNotIn("-DataDir no puede", res.stdout + res.stderr)

    # n8n takes the model key from its encrypted credential, never from the environment. The
    # ANTHROPIC_API_KEY that live_credential.py needs is set only for the process that runs the
    # import (never at user or system level), but if a shell that has it starts n8n, it must not
    # reach the n8n process. A fake n8n.cmd first on PATH reports only whether the variable is
    # defined, never its value.
    def test_n8n_does_not_inherit_the_api_key(self):
        fake_bin = os.path.join(self.tmp, "bin")
        os.makedirs(fake_bin)
        with open(os.path.join(fake_bin, "n8n.cmd"), "w", encoding="ascii") as fh:
            fh.write("@echo off\r\nif defined ANTHROPIC_API_KEY (echo KEY-PRESENT) else (echo KEY-ABSENT)\r\n")
        env = dict(os.environ, PATH=fake_bin + os.pathsep + os.environ.get("PATH", ""),
                   ANTHROPIC_API_KEY="fake-value-for-the-test")
        command = "& '%s' -DataDir '%s' -Port 5699 -N8nArgs @('list:workflow')" % (
            SCRIPT, os.path.join(self.tmp, "data"))
        res = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                             capture_output=True, text=True, timeout=60, env=env)
        self.assertIn("KEY-ABSENT", res.stdout, res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
