"""Write the credentials n8n imports: the webhook token and, for mock runs, the fake Anthropic key.

    python scripts/mock_credential.py --out <folder outside the repo>/cred-local.json
    python scripts/mock_credential.py --out <...>/cred-local.json --webhook-only   # live runs

Two credentials go into the JSON, which is git-ignored by name (cred*.json) and only used with
`n8n import:credentials`:
  - "Inbox triage webhook token" (httpHeaderAuth): the four webhooks require the header
    X-Inbox-Token with this value. The token is read from --token-file, or created there with
    secrets.token_urlsafe(32) if the file does not exist. The default file is
    .n8n-data/webhook-token.txt, which git ignores. eval/run.py reads the same file. The token is
    never printed.
  - "Anthropic (inbox triage)": a placeholder key and the mock's base URL on 127.0.0.1. Left out
    with --webhook-only. The real key is imported by scripts/live_credential.py, which reads it
    from ANTHROPIC_API_KEY and deletes its temporary file; it is never written into the repo.
"""

import argparse
import json
import os
import pathlib
import secrets
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
ANTHROPIC_ID = "inboxTriageLlm01"  # the ids the workflows reference
ANTHROPIC_NAME = "Anthropic (inbox triage)"
HOOK_ID = "inboxTriageHook1"
HOOK_NAME = "Inbox triage webhook token"
TOKEN_HEADER = "X-Inbox-Token"
DEFAULT_TOKEN_FILE = ROOT / ".n8n-data" / "webhook-token.txt"


def load_or_create_token(path):
    path = pathlib.Path(path)
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token, False
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token, True


def credentials(token, mock_url=None):
    creds = [{"id": HOOK_ID, "name": HOOK_NAME, "type": "httpHeaderAuth",
              "data": {"name": TOKEN_HEADER, "value": token}}]
    if mock_url:
        creds.append({"id": ANTHROPIC_ID, "name": ANTHROPIC_NAME, "type": "anthropicApi",
                      "data": {"apiKey": "mock-placeholder-not-a-key", "url": mock_url}})
    return creds


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="where to write the JSON (keep it outside the repo)")
    ap.add_argument("--token-file", default=str(DEFAULT_TOKEN_FILE))
    ap.add_argument("--mock-url", default="http://127.0.0.1:8099")
    ap.add_argument("--webhook-only", action="store_true", help="leave out the fake Anthropic credential")
    args = ap.parse_args(argv)
    out = pathlib.Path(args.out).resolve()
    if ROOT in out.parents and not out.name.startswith("cred"):
        print("refusing to write a credential inside the repo under a name git does not ignore", file=sys.stderr)
        return 2
    token, created = load_or_create_token(args.token_file)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(credentials(token, None if args.webhook_only else args.mock_url), fh, indent=2)
        fh.write("\n")
    print("wrote %s; webhook token %s %s" % (out, "created in" if created else "read from", args.token_file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
