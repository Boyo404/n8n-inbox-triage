"""Runs the JavaScript of individual Code nodes in Node with stubbed n8n globals (skipped without node)."""

import json
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NODE = shutil.which("node")

RUNNER = r"""
const [wfPath, nodeName, ctxJson] = process.argv.slice(1);
const wf = require(wfPath);
const node = wf.nodes.find((n) => n.name === nodeName);
const ctx = JSON.parse(ctxJson);
const wrap = (items) => ({ first: () => items[0], all: () => items, item: items[0] });
const $input = wrap((ctx.input || []).map((json) => ({ json })));
const $ = (name) => wrap((ctx.nodes[name] || []).map((json) => ({ json })));
const $execution = { id: ctx.executionId || '1' };
const $runIndex = ctx.runIndex || 0;
const $prevNode = { name: ctx.prevNode || '' };
const fn = new Function('$input', '$', '$execution', '$runIndex', '$prevNode', node.parameters.jsCode);
console.log(JSON.stringify(fn($input, $, $execution, $runIndex, $prevNode)));
"""


def run_code_node(workflow, node_name, **ctx):
    ctx.setdefault("nodes", {})
    path = os.path.join(ROOT, "workflows", workflow)
    res = subprocess.run([NODE, "-e", RUNNER, path, node_name, json.dumps(ctx)], capture_output=True, text=True,
                         encoding="utf-8", check=True)
    return [item["json"] for item in json.loads(res.stdout)]


@unittest.skipUnless(NODE, "node is not installed")
class DuplicateResponseTest(unittest.TestCase):
    ROW = {"message_id": "m1", "label": "complaint", "customer_name": None, "requested_date": None,
           "service": "facial", "reply_status": "pending_approval"}

    def test_alert_stored_as_one_is_true(self):
        # A boolean column can come back from the database as 1.
        out = run_code_node("inbox-triage.json", "Duplicate response", input=[{**self.ROW, "alert": 1}])
        self.assertIs(out[0]["alert"], True)
        self.assertIs(out[0]["duplicate"], True)

    def test_alert_true_and_false(self):
        self.assertIs(run_code_node("inbox-triage.json", "Duplicate response",
                                    input=[{**self.ROW, "alert": True}])[0]["alert"], True)
        self.assertIs(run_code_node("inbox-triage.json", "Duplicate response",
                                    input=[{**self.ROW, "alert": 0}])[0]["alert"], False)


if __name__ == "__main__":
    unittest.main()
