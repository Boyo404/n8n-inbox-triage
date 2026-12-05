"""Write the fake Anthropic credential that points n8n at the local mock model.

    python scripts/mock_credential.py --out <folder outside the repo>/cred-mock.json

The API key is a placeholder that the mock ignores; the base URL is the mock
on 127.0.0.1. The file is git-ignored by name (cred*.json) and is only used
with `n8n import:credentials`. It is never exported back.

A real key is never written to a file: for live runs the credential is
created in the n8n editor (SPEC section 2).
"""

import argparse
import json
import sys

CREDENTIAL_ID = "inboxTriageLlm01"  # the id the workflows reference
CREDENTIAL_NAME = "Anthropic (inbox triage)"


def credential(mock_url):
    return [{
        "id": CREDENTIAL_ID,
        "name": CREDENTIAL_NAME,
        "type": "anthropicApi",
        "data": {"apiKey": "mock-placeholder-not-a-key", "url": mock_url},
    }]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, help="where to write the JSON (keep it outside the repo)")
    ap.add_argument("--mock-url", default="http://127.0.0.1:8099")
    args = ap.parse_args(argv)
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(credential(args.mock_url), fh, indent=2)
        fh.write("\n")
    print("wrote %s (base URL %s)" % (args.out, args.mock_url))
    return 0


if __name__ == "__main__":
    sys.exit(main())
