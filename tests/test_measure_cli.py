"""The PR-gate path CI runs: `costguard measure` on both sides, then `costguard gate`."""

import json
import tempfile
import unittest
from pathlib import Path

from costguard.__main__ import main as cli


class MeasureGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def measure(self, name, workload):
        path = self.tmp / f"{name}.workload.json"
        path.write_text(json.dumps(workload))
        out = self.tmp / f"{name}.json"
        self.assertEqual(cli(["measure", "--workload", str(path), "--name", name, "--output", str(out)]), 0)
        return out

    def gate(self, base, head):
        md = self.tmp / "report.md"
        code = cli(["gate", "--baseline", str(base), "--candidate", str(head), "--pricing", "examples/pricing.json",
                    "--policy", "examples/policy.json", "--json-output", str(self.tmp / "r.json"),
                    "--markdown-output", str(md)])
        return code, md.read_text()

    def test_checked_in_workload_is_measurable_and_unchanged_workload_passes(self):
        config = json.loads(Path("costguard.workload.json").read_text())
        base, head = self.measure("base", config), self.measure("head", config)
        code, markdown = self.gate(base, head)
        self.assertEqual(code, 0)
        self.assertIn("offline simulator", markdown)

    def test_more_context_fails_the_gate(self):
        base = self.measure("base", {"top_k": 2, "provider": "simulator"})
        head = self.measure("head", {"top_k": 8, "provider": "simulator"})
        code, markdown = self.gate(base, head)
        self.assertEqual(code, 1)
        self.assertIn("ECSO increase", markdown)

    def test_unknown_workload_fields_are_rejected(self):
        path = self.tmp / "bad.json"
        path.write_text(json.dumps({"top_k": 2, "topk": 8}))
        self.assertEqual(cli(["measure", "--workload", str(path), "--output", str(self.tmp / "x.json")]), 2)


if __name__ == "__main__":
    unittest.main()
