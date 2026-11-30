"""
Run CostGuard's PR gate locally, exactly as .github/workflows/pr-gate.yml does.

Baseline: costguard.workload.json as checked in. Candidate: a workload file you pass, or by default
a sample "PR" that retrieves more context (top_k 2 -> 6). Both sides are measured, recorded as
ExecutionArtifacts and gated by the same CLI command CI runs; the markdown printed is what the
workflow would post on the pull request.

    python simulate_pr_bot.py [--candidate-workload my_change.json]
"""

import argparse
import json
import tempfile
from pathlib import Path

from costguard.__main__ import main as cli

SAMPLE_PR = {"top_k": 6, "provider": "simulator", "max_tokens": 256}


def run(candidate_workload: str | None) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        if candidate_workload is None:
            candidate_workload = str(tmp / "candidate.workload.json")
            Path(candidate_workload).write_text(json.dumps(SAMPLE_PR))
        print(f"baseline workload:  costguard.workload.json  {Path('costguard.workload.json').read_text().strip()}")
        print(f"candidate workload: {candidate_workload}  {Path(candidate_workload).read_text().strip()}\n")
        cli(["measure", "--name", "baseline", "--output", str(tmp / "baseline.json")])
        cli(["measure", "--workload", candidate_workload, "--name", "candidate",
             "--output", str(tmp / "candidate.json")])
        code = cli(["gate", "--baseline", str(tmp / "baseline.json"), "--candidate", str(tmp / "candidate.json"),
                    "--pricing", "examples/pricing.json", "--policy", "examples/policy.json",
                    "--monthly-requests", "250000", "--json-output", str(tmp / "report.json"),
                    "--markdown-output", str(tmp / "report.md")])
        print("\n--- PR comment ---------------------------------------------------------")
        print((tmp / "report.md").read_text())
        print("------------------------------------------------------------------------")
        print({0: "Gate PASSED (exit 0): merge allowed.",
               1: "Gate FAILED (exit 1): the check blocks the merge.",
               }.get(code, f"Gate INCONCLUSIVE (exit {code}): the check blocks the merge until evidence is complete."))
        return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--candidate-workload")
    raise SystemExit(run(parser.parse_args().candidate_workload))
