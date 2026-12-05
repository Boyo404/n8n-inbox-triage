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


def run(n8n_args, data_dir):
    quoted = ",".join("'%s'" % a.replace("'", "''") for a in n8n_args)
    command = "& '%s' -DataDir '%s' -Port 5699 -N8nArgs @(%s)" % (SCRIPT, data_dir, quoted)
    return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
                          capture_output=True, text=True, timeout=60)


@unittest.skipUnless(POWERSHELL, "PowerShell is not available")
class ArrancarAllowListTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assertRefused(self, n8n_args, data_dir=None):
        res = run(n8n_args, data_dir or self.tmp)
        self.assertNotEqual(res.returncode, 0, res.stdout)
        self.assertIn("arrancar.ps1:", res.stdout + res.stderr)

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

    def test_old_n8n_folder(self):
        self.assertRefused(["list:workflow"], data_dir=os.path.join(os.path.expanduser("~"), ".n8n"))


if __name__ == "__main__":
    unittest.main()
