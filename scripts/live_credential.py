"""Import the real Anthropic credential into n8n, pointed at the logging proxy (live runs).

    python scripts/live_credential.py [--data-dir .n8n-data] [--port 5680] [--proxy-url http://127.0.0.1:8098]

Run it with n8n STOPPED, from PowerShell or Windows Terminal, and paste the key when it asks: the
prompt does not show what is typed, and the key is kept out of the shell history. If
ANTHROPIC_API_KEY is set for this process the script uses it instead and does not ask. Never store
the variable at user or system level: every process the user starts inherits it, coding assistants
included. This script is the only one that needs the key; eval/run.py
and eval/proxy.py do not (the key reaches the proxy as a header from n8n's credential, and the
proxy never writes headers down). What it does:
  0. warns if ANTHROPIC_API_KEY is also stored at user or system level (Windows registry). Only the
     name is looked up; the value is never read;
  1. reads the key from ANTHROPIC_API_KEY or, if the variable is not set and stdin is a terminal,
     asks for it with getpass (nothing else: no argument, no file). With no console on stdin (a
     pipe, a file or a redirect from NUL) and no variable it stops with exit code 2;
  2. writes the credential JSON to a new file in the user's temp folder, outside the repo. On
     Windows, before the key is written, the file's whole access list is replaced by one entry for
     the account this process runs as (its SID, taken from the process token), the account is made
     the owner, and the list is read back: any other entry stops the run;
  3. imports it with `arrancar.ps1 -N8nArgs import:credentials` (already on its allow list). The
     command line carries only the file path; the child process does not inherit ANTHROPIC_API_KEY.
     n8n encrypts the data with its own key when it imports it;
  4. deletes the file in a `finally`, and fails if it is still there. Any cred-live-* file that an
     earlier run could not delete is deleted at the start of the next run;
  5. searches, byte by byte, for the key in clear (UTF-8 and UTF-16) in the n8n data folder, the
     repo (except .git, the sealed data/holdout.jsonl and n8n's .n8n/config, which holds its
     encryption key and is never opened) and any cred-live-* file left in the temp
     folder, and prints only how
     many files contain it. Any hit is exit code 1.

The credential keeps the id and name the workflows use ("Anthropic (inbox triage)"), so it
replaces the mock one. Its Base URL is the proxy, so n8n can only reach the API through it: with
the proxy stopped, model calls fail instead of spending without a log.

The key is never printed. n8n's own output is shown with the key replaced by ***.
"""

import argparse
import ctypes
import getpass
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import warnings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(1, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eval"))
from mock_credential import ANTHROPIC_ID, ANTHROPIC_NAME  # noqa: E402
from proxy import is_loopback_url  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
ARRANCAR = ROOT / "arrancar.ps1"
ENV_VAR = "ANTHROPIC_API_KEY"
SKIP_IN_REPO = {ROOT / ".git", ROOT / "data" / "holdout.jsonl"}  # holdout: sealed, never opened
# Where Windows keeps persistent environment variables: (root key name, subkey, scope shown to the user).
PERSISTENT_ENV_KEYS = (
    ("HKEY_CURRENT_USER", "Environment", "user"),
    ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment", "system"),
)


PROMPT = "Anthropic API key (not shown as you type): "


def is_terminal(stream=None):
    """True only if `stream` (default: stdin) is an interactive terminal.

    On Windows isatty() is also true for the NUL device (`< NUL`, `< /dev/null`), and getpass would
    then wait for console input forever, so there the stream must also be a console (GetConsoleMode
    succeeds on its handle).
    """
    stream = sys.stdin if stream is None else stream
    try:
        if not stream.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        get_mode = ctypes.windll.kernel32.GetConsoleMode
        get_mode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_mode.restype = ctypes.c_int
        return bool(get_mode(handle, ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):  # io.UnsupportedOperation is both
        return False


def ask_key(terminal=is_terminal, prompt=getpass.getpass):
    """(key, None) with the key typed at a terminal, or (None, reason). The key is never echoed.

    getpass only hides what is typed when it controls a terminal; otherwise it warns and reads stdin
    with echo. So a stdin that is not a terminal is refused before getpass is called, and the warning
    is turned into a refusal too.
    """
    if not terminal():
        return None, ("%s is not set and there is no terminal to ask for the key (stdin is a pipe "
                      "or a file). Run the script from PowerShell or Windows Terminal, or set the "
                      "variable only for this process." % ENV_VAR)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            key = (prompt(PROMPT) or "").strip()
        except getpass.GetPassWarning:
            return None, "the key could not be read without echo: run the script from PowerShell or Windows Terminal"
        except (EOFError, KeyboardInterrupt):
            return None, "no key entered: nothing was imported"
    if not key:
        return None, "no key entered: nothing was imported"
    return key, None


def is_local(url):
    """The Base URL stored with the key: exact loopback host, no `@`, a port from 1024 to 65535."""
    return is_loopback_url(url)


def persistent_scopes(name, keys=PERSISTENT_ENV_KEYS):
    """Scopes ("user", "system") where Windows stores `name` as a persistent environment variable.

    Only the existence of the value is checked: RegQueryValueExW is called with no data buffer, so
    the value itself is never read into this process (winreg's QueryValueEx and EnumValue would
    return it). Off Windows, or if the registry cannot be read, the answer is an empty list.
    """
    if os.name != "nt":
        return []
    import ctypes
    import winreg
    query = ctypes.windll.advapi32.RegQueryValueExW
    query.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                      ctypes.c_void_p, ctypes.c_void_p]
    query.restype = ctypes.c_long
    found = []
    for root, subkey, scope in keys:
        try:
            with winreg.OpenKey(getattr(winreg, root), subkey, 0, winreg.KEY_QUERY_VALUE) as handle:
                if query(handle.handle, name, None, None, None, None) == 0:  # ERROR_SUCCESS: it exists
                    found.append(scope)
        except OSError:
            continue
    return found


def port_in_use(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        return sock.connect_ex((host, port)) == 0


def credential_json(key, proxy_url):
    return json.dumps([{"id": ANTHROPIC_ID, "name": ANTHROPIC_NAME, "type": "anthropicApi",
                        "data": {"apiKey": key, "url": proxy_url}}], indent=2) + "\n"


def current_user_sid():
    """Windows: the SID of the account this process runs as, read from its token (not from USERNAME)."""
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # 1 = TokenUser
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        psid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]  # TOKEN_USER.User.Sid
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(psid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)


def _security_text(path=None, sddl=None):
    """Windows: owner and access list as SDDL, read from a file or normalized from an SDDL string,
    so that both sides of a comparison are written the same way."""
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi32.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    info = 0x1 | 0x4  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    if sddl is not None:
        psd = ctypes.c_void_p()
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(psd), None):
            raise ctypes.WinError(ctypes.get_last_error())
        sd, owned = psd, True
    else:
        size = wintypes.DWORD()
        advapi32.GetFileSecurityW(str(path), info, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetFileSecurityW(str(path), info, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sd, owned = ctypes.cast(buf, ctypes.c_void_p), False
    try:
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, info, ctypes.byref(text), None):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value
        finally:
            kernel32.LocalFree(text)
    finally:
        if owned:
            kernel32.LocalFree(sd)


def _set_security(path, sddl):
    """Windows: replaces the owner and the whole access list of `path`, which no longer inherits."""
    from ctypes import wintypes
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    advapi32.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    psd = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(psd), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # OWNER | DACL | PROTECTED_DACL: inherited entries are dropped along with every explicit one.
        if not advapi32.SetFileSecurityW(str(path), 0x1 | 0x4 | 0x80000000, psd):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.LocalFree(psd)


def restrict_to_user(path):
    """Leaves the file readable only by the account this process runs as. Returns a readable summary.

    Windows: the owner and the whole access list are replaced (a single full-control entry for the
    token's SID, protected from inheritance), then read back. Editing the list with icacls
    /inheritance:r /grant:r was not enough: entries the file got explicitly when it was created, for
    instance SYSTEM and Administrators when the folder has nothing to inherit, stayed in place.
    """
    if os.name != "nt":
        os.chmod(path, 0o600)
        return "chmod 600"
    sid = current_user_sid()
    wanted = "O:%sD:P(A;;FA;;;%s)" % (sid, sid)
    _set_security(path, wanted)
    actual = _security_text(path=path)
    if actual != _security_text(sddl=wanted):
        raise OSError("the temporary file still grants access to other accounts: %s" % actual)
    shown = subprocess.run(["icacls", str(path)], capture_output=True, text=True).stdout
    return " ".join(shown.replace(str(path), "").split())


def import_command(data_dir, port, cred_path):
    quote = lambda s: "'" + str(s).replace("'", "''") + "'"
    command = "& %s -DataDir %s -Port %d -N8nArgs @('import:credentials', %s)" % (
        quote(ARRANCAR), quote(data_dir), port, quote("--input=%s" % cred_path))
    return [shutil.which("powershell") or "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-Command", command]


def run_import(cmd, env):
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
    return res.returncode, (res.stdout or "") + (res.stderr or "")


def remove_file(path):
    """Deletes a file; True if it is gone. Never raises, so a failure cannot hide the warning."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return not path.exists()


def remove_leftovers(temp_dir):
    """Deletes the cred-live-* files an earlier run could not delete. (deleted, still there)."""
    deleted = left = 0
    for path in sorted(temp_dir.glob("cred-live-*")):
        if path.is_file():
            if remove_file(path):
                deleted += 1
            else:
                left += 1
    return deleted, left


def redact(text, key):
    return text.replace(key, "***") if key else text


def files_containing(key, roots, skip=()):
    """Files under `roots` whose bytes contain the key in UTF-8 or UTF-16-LE. Never prints contents."""
    needles = (key.encode("utf-8"), key.encode("utf-16-le"))
    skip = {pathlib.Path(p).resolve() for p in skip}
    hits, scanned = [], 0
    stack = [pathlib.Path(r) for r in roots if pathlib.Path(r).exists()]
    seen = set()
    while stack:
        path = stack.pop()
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in skip or resolved in seen:
            continue
        seen.add(resolved)
        if path.is_dir() and not path.is_symlink():
            try:
                stack.extend(path.iterdir())
            except OSError:
                continue
        elif path.is_file():
            try:
                data = path.read_bytes()
            except OSError:
                continue
            scanned += 1
            if any(n in data for n in needles):
                hits.append(path)
    return hits, scanned


def main(argv=None, environ=None, runner=run_import, scopes=persistent_scopes, terminal=is_terminal,
         prompt=getpass.getpass):
    environ = os.environ if environ is None else environ
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", default=str(ROOT / ".n8n-data"))
    ap.add_argument("--port", type=int, default=5680, help="n8n's port, which must be free (n8n stopped)")
    ap.add_argument("--proxy-url", default="http://127.0.0.1:8098", help="Base URL stored in the credential")
    ap.add_argument("--temp-dir", default=None, help="where the temporary file goes (default: the user's temp)")
    args = ap.parse_args(argv)

    temp_dir = pathlib.Path(args.temp_dir or tempfile.gettempdir()).resolve()
    if temp_dir == ROOT or ROOT in temp_dir.parents:
        print("refusing: the temporary file must be outside the repo", file=sys.stderr)
        return 2
    # Before any other check, so that a run refused for another reason still cleans up.
    deleted, left = remove_leftovers(temp_dir)
    if deleted or left:
        print("cred-live-* files left by an earlier run: %d deleted, %d could not be deleted" % (deleted, left))

    stored = scopes(ENV_VAR)
    if stored:
        print("warning: %s is stored at %s level, so every process inherits it, coding assistants "
              "included. Remove it from there and set it only for the process that runs this import."
              % (ENV_VAR, " and ".join(stored)), file=sys.stderr)
    # Checked before the key is asked for, so nobody types it in for a run that is refused anyway.
    if not is_local(args.proxy_url):
        print("refusing: the Base URL must be the local proxy (http://127.0.0.1:<port>)", file=sys.stderr)
        return 2
    if port_in_use(args.port):
        print("port %d is in use: stop n8n before importing" % args.port, file=sys.stderr)
        return 2
    key = (environ.get(ENV_VAR) or "").strip()
    if not key:
        key, reason = ask_key(terminal, prompt)
        if not key:
            print(reason, file=sys.stderr)
            return 2

    fd, name = tempfile.mkstemp(prefix="cred-live-", suffix=".json", dir=str(temp_dir))
    path = pathlib.Path(name)
    code, output, gone = 1, "", False
    try:
        acl = restrict_to_user(path)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fd = None
            fh.write(credential_json(key, args.proxy_url))
        print("temporary file %s; access: %s" % (path, acl))
        child_env = {k: v for k, v in environ.items() if k.upper() != ENV_VAR}
        code, output = runner(import_command(args.data_dir, args.port, path), child_env)
    finally:
        if fd is not None:
            os.close(fd)
        gone = remove_file(path)
        if not gone:  # printed here so that it also shows when the import raised
            print("the temporary file could not be deleted: %s. It holds the key in clear: delete it by "
                  "hand; the next run of this script tries again." % path, file=sys.stderr, flush=True)
    if not gone:
        return 1
    print(redact(output, key).strip())
    print("temporary file deleted: %s" % (not path.exists()))
    if code != 0:
        print("import failed with exit code %d" % code, file=sys.stderr)
        return 1

    leftovers = sorted(temp_dir.glob("cred-live-*"))
    # n8n's own encryption key (<data>/.n8n/config) is never opened (ENTORNO.md).
    skip = set(SKIP_IN_REPO) | {pathlib.Path(args.data_dir) / ".n8n" / "config"}
    hits, scanned = files_containing(key, [args.data_dir, ROOT] + leftovers, skip=skip)
    print("key in clear: %d of %d files (n8n data folder, repo without .git and the holdout, "
          "cred-live-* files left in the temp folder: %d)"
          % (len(hits), scanned, len(leftovers)))
    for hit in hits:
        print("  found in %s" % hit, file=sys.stderr)
    print("Base URL: %s. Start n8n with arrancar.ps1; live runs go through eval/run.py --mode live." % args.proxy_url)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
