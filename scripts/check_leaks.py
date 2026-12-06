"""Scan the working tree and the whole git history for things that must not ship.

    python scripts/check_leaks.py
    python scripts/check_leaks.py --terms ../private-terms.txt

What it looks for:
  - Mexican tax ids (RFC, CURP), personal e-mail addresses, home-folder paths
    on Windows, macOS and Linux, and API keys or private keys;
  - every file in the tree that can ship: what git tracks plus what it does not
    ignore (`git ls-files --cached --others --exclude-standard`), so a new file
    counts before it is added. What .gitignore or .git/info/exclude keep out
    (local notes, n8n's data folder) never ships and is not scanned. Outside a
    git repository every file is walked;
  - every patch in `git log -p --all`, so a secret deleted later still counts;
  - the author and committer of every commit, which must be the public
    identity below, and model trailers in commit messages.
  - non-empty pinData in workflows/*.json, in the tree and in the history.

Adapted for this repo:
  - `.n8n-data/` (n8n's local database, encryption key and logs) is never read;
  - `data/holdout.jsonl` is never read, neither in the tree nor in the
    history: it stays sealed until the blind run (SPEC section 10.2). Its fake
    data is checked by the dataset's own reviewer, not by this scan;
  - e-mail domains reserved by RFC 2606 (example.com/.org/.net and the .test
    and .example top-level domains) are allowed, as the labeling guide says.

Private terms (places, names of other people) are not written in this repo:
they would leak by being listed. Pass them with --terms or the environment
variable LEAK_TERMS_FILE, one per line, # for comments. Without a list the
scan still runs the generic patterns and says that the private list was not
checked.

Exit code 0 when nothing is found, 1 when something is, 2 when git fails.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

EXPECTED_NAME = "Boyo404"
EXPECTED_EMAIL = "213715958+Boyo404@users.noreply.github.com"

ALLOWED_EMAIL_DOMAINS = (
    "users.noreply.github.com",
    "example.com",
    "example.org",
    "example.net",
    "test",
    "example",
)

SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".n8n-data"}
SKIP_SUFFIXES = (".pyc",)
# Sealed file: never opened by this scan (see the module docstring).
SKIP_FILES = {"data/holdout.jsonl"}

# Generic patterns. Each one is written so that its own source text does not
# match it: the scanner reads this file too.
PATTERNS = [
    ("rfc", re.compile(r"\b[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}\b")),
    ("curp", re.compile(r"\b[A-Z]{4}\d{6}[HM][A-Z]{5}[A-Z0-9]\d\b")),
    ("email", re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+-]*@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")),
    ("home path", re.compile(r"(?i)\b[a-z]:[\\/]{1,2}users[\\/]{1,2}[^\\/\s]+")),
    ("home path", re.compile(r"(?i)(?<![a-z0-9])/(?:[a-z]/users|users|home)/[a-z0-9._-]+/")),
    ("cloud folder", re.compile(r"(?i)\bonedrive\b")),
    ("anthropic key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")),
    ("openai key", re.compile(r"\bsk-[A-Za-z0-9]{32,}")),
    ("aws key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("google key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "secret assignment",
        re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password)\b\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']"),
    ),
]

# Model trailers anywhere in a commit message, not only at the start of a line.
MODEL_TRAILERS = re.compile(
    r"(?im)^\s*co-authored-by:|^\s*generated with\b|generated with \[?claude|noreply@anthropic\.com"
    "|\U0001F916"
)

# Pinned test data in an exported workflow ("pinData" with content) ships whatever was pinned,
# often real request bodies. An added patch line where "pinData": { is not followed by } is non-empty,
# whether the export is indented over many lines or written on one.
PINDATA_ADDED = re.compile(r'^\+.*"pinData"\s*:\s*\{(?!\s*\})')


def fold(text):
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn").lower()


def load_terms(path):
    terms = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#"):
                terms.append(line)
    return terms


def term_patterns(terms):
    out = []
    for term in terms:
        words = [re.escape(w) for w in fold(term).split()]
        out.append((term, re.compile(r"(?<![a-z0-9])" + r"\s+".join(words) + r"(?![a-z0-9])")))
    return out


def mask(text):
    text = text.strip()
    if len(text) <= 4:
        return text[:1] + "***"
    return text[:2] + "***" + text[-2:]


def allowed_domain(domain):
    """Exact allowed domain or one of its subdomains, nothing else."""
    domain = domain.lower()
    return any(domain == d or domain.endswith("." + d) for d in ALLOWED_EMAIL_DOMAINS)


def scan_text(text, where, terms=()):
    """Findings in one piece of text: [(where, kind, masked match)]."""
    findings = []
    for kind, rx in PATTERNS:
        for m in rx.finditer(text):
            if kind == "email" and allowed_domain(m.group(1)):
                continue
            findings.append((where, kind, mask(m.group(0))))
    if terms:
        folded = fold(text)
        for term, rx in terms:
            for m in rx.finditer(folded):
                findings.append((where, "private term", mask(term)))
    return findings


def tree_files(root):
    """Paths (relative, with /) that git tracks or does not ignore, or None if root is not a repository.

    Raises RuntimeError when root is a repository and git ls-files fails: a failure never means "no files".
    """
    try:
        probe = subprocess.run(["git", "-C", root, "rev-parse", "--show-toplevel"], capture_output=True, check=False)
    except OSError:
        return None
    if probe.returncode != 0:
        return None
    listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    return sorted({p for p in listed.stdout.decode("utf-8", errors="replace").split("\0") if p})


def iter_tree(root):
    files = tree_files(root)
    if files is not None:
        for rel in files:
            parts = rel.split("/")
            if any(part in SKIP_DIRS for part in parts[:-1]) or rel.endswith(SKIP_SUFFIXES) or rel in SKIP_FILES:
                continue
            path = os.path.join(root, *parts)
            if os.path.isfile(path):  # a tracked file deleted in the working tree is skipped
                yield path
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(SKIP_SUFFIXES):
                continue
            path = os.path.join(dirpath, name)
            if os.path.relpath(path, root).replace(os.sep, "/") in SKIP_FILES:
                continue
            yield path


def read_text(path):
    with open(path, "rb") as fh:
        data = fh.read()
    if b"\0" in data:
        return None
    return data.decode("utf-8", errors="replace")


def scan_tree(root, terms=()):
    findings = []
    for path in iter_tree(root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        findings += scan_text(rel, "path " + rel, terms)
        text = read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            findings += scan_text(line, "%s:%d" % (rel, lineno), terms)
    return findings + scan_pindata(root)


def pindata_in_patch(lines):
    """.json files in a patch that get a non-empty pinData added (workflow exports)."""
    hits, patch_file = [], None
    for line in lines:
        if line.startswith("diff --git "):
            patch_file = None
        elif line.startswith("+++ "):
            patch_file = line[6:] if line.startswith("+++ b/") else None
        elif patch_file and patch_file.endswith(".json") and PINDATA_ADDED.search(line):
            if patch_file not in hits:
                hits.append(patch_file)
    return hits


def scan_pindata(root):
    """Exported workflows in workflows/ must have an empty pinData."""
    findings = []
    folder = os.path.join(root, "workflows")
    if not os.path.isdir(folder):
        return findings
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                pin = json.load(fh).get("pinData")
        except (OSError, ValueError, AttributeError):
            findings.append(("workflows/" + name, "unreadable workflow", ""))
            continue
        if pin:
            findings.append(("workflows/" + name, "pinData", "%d pinned node(s)" % len(pin)))
    return findings


def git(root, *args, ok=(0,)):
    """Run git; any exit code outside `ok` is an error, never an empty result."""
    try:
        proc = subprocess.run(["git", "-C", root] + list(args), capture_output=True, check=False)
    except OSError as exc:
        raise RuntimeError("git could not run: %s" % exc)
    if proc.returncode not in ok:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError("git %s failed (%d): %s" % (args[0], proc.returncode, err))
    return proc


def scan_history(root, terms=(), name=EXPECTED_NAME, email=EXPECTED_EMAIL):
    """Findings in every commit: identity, trailers and patches.

    Returns (findings, commits_scanned), or (None, 0) for a repository with no
    commits yet. Raises RuntimeError when git fails or root is not a repository.
    """
    git(root, "rev-parse", "--git-dir")
    probe = git(root, "rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1))
    if probe.returncode != 0:
        return None, 0
    fmt = "%H%x00%an%x00%ae%x00%cn%x00%ce%x00%B%x1e"
    meta = git(root, "log", "--all", "--format=" + fmt)
    findings = []
    commits = 0
    for record in meta.stdout.decode("utf-8", errors="replace").split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        commits += 1
        sha, an, ae, cn, ce, body = record.split("\x00", 5)
        where = "commit " + sha[:10]
        if (an, ae) != (name, email):
            findings.append((where, "author", mask(an) + " <" + mask(ae) + ">"))
        if (cn, ce) != (name, email):
            findings.append((where, "committer", mask(cn) + " <" + mask(ce) + ">"))
        for m in MODEL_TRAILERS.finditer(body):
            findings.append((where, "model trailer", mask(m.group(0))))
        for line in body.splitlines():
            findings += scan_text(line, where + " message", terms)
    excludes = [":(exclude)" + f for f in sorted(SKIP_FILES)]
    patches = git(root, "log", "--all", "-p", "--no-color", "--format=commit %H", "--", ".", *excludes)
    current = "history"
    patch_file = None
    for line in patches.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("commit ") and len(line) == 47:
            current = "commit " + line[7:17] + " patch"
            patch_file = None
            continue
        if line.startswith("+++ "):
            patch_file = line[6:] if line.startswith("+++ b/") else None
        elif patch_file and patch_file.endswith(".json") and PINDATA_ADDED.search(line):
            findings.append((current + " " + patch_file, "pinData", "non-empty pinData added"))
        findings += scan_text(line, current, terms)
    return findings, commits


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scan the tree and the git history for leaks.")
    ap.add_argument("--root", default=ROOT, help="repository root (default: this repo)")
    ap.add_argument("--terms", default=os.environ.get("LEAK_TERMS_FILE"), help="file with private terms")
    ap.add_argument("--no-history", action="store_true", help="skip git history")
    args = ap.parse_args(argv)

    terms = ()
    if args.terms:
        terms = term_patterns(load_terms(args.terms))
        print("private terms: %d loaded" % len(terms))
    else:
        print("private terms: NOT CHECKED (no --terms and no LEAK_TERMS_FILE)")

    try:
        mode = "git ls-files: tracked and not ignored" if tree_files(args.root) is not None else "not a git repository: every file"
        findings = scan_tree(args.root, terms)
    except RuntimeError as exc:
        print("tree: ERROR %s" % exc)
        return 2
    print("tree: scanned (%s; skipped: %s)" % (mode, ", ".join(sorted(SKIP_FILES | {".n8n-data/"}))))
    if not args.no_history:
        try:
            hist, commits = scan_history(args.root, terms)
        except RuntimeError as exc:
            print("history: ERROR %s" % exc)
            return 2
        if hist is None:
            print("history: no commits yet")
        else:
            print("history: %d commits scanned (identity, trailers, patches)" % commits)
            findings += hist

    for where, kind, sample in findings:
        print("LEAK  %-18s %s  %s" % (kind, where, sample))
    print("findings: %d" % len(findings))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
