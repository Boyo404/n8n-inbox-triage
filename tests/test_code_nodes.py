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


@unittest.skipUnless(NODE, "node is not installed")
class ApprovalRaceTest(unittest.TestCase):
    REQ = {"Approval request": [{"message_id": "m1", "decision": "approve", "approver": "a"}]}

    def won(self, row, execution_id="7"):
        return run_code_node("approve.json", "Won the update?", input=[row], nodes=self.REQ, executionId=execution_id)[0]

    def test_own_stamp_wins(self):
        self.assertEqual(self.won({"id": 1, "reply_status": "approved", "decision_execution": "7"}), {"ok": True})

    def test_other_stamp_or_no_row_is_409(self):
        for row in ({"id": 1, "reply_status": "approved", "decision_execution": "8"}, {}):
            with self.subTest(row=row):
                out = self.won(row)
                self.assertFalse(out["ok"])
                self.assertEqual(out["http_status"], 409)


@unittest.skipUnless(NODE, "node is not installed")
class ErrorRowTest(unittest.TestCase):
    REQ = {"Validate request": [{"message_id": "m1", "request_id": "r1"}]}

    def code_for(self, message):
        out = run_code_node("inbox-triage.json", "Error row", input=[{"error": message}], nodes=self.REQ,
                            prevNode="Classify")
        return out[0]["error_code"]

    def test_parse_failures_are_bad_output(self):
        # 2.18.5 wording, then 2.49.9 wording
        self.assertEqual(self.code_for('Failed to parse. Text: "x". Error: SyntaxError'), "MODEL_BAD_OUTPUT")
        self.assertEqual(self.code_for("Model output doesn't fit required format"), "MODEL_BAD_OUTPUT")

    def test_service_errors_are_unavailable(self):
        self.assertEqual(self.code_for("The service failed to process your request"), "MODEL_UNAVAILABLE")

    def test_detail_never_quotes_model_output(self):
        out = run_code_node("inbox-triage.json", "Error row", nodes=self.REQ, prevNode="Classify",
                            input=[{"error": 'Failed to parse. Text: "hola mi tel 55 1234 5678"'}])
        self.assertNotIn("5678", out[0]["detail"])


if __name__ == "__main__":
    unittest.main()
