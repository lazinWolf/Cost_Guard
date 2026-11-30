"""`costguard verify`: the PR gate accepts a recorded run only for the configuration it measured."""

import tempfile
import unittest
from pathlib import Path

from costguard import runner
from costguard.__main__ import main as cli
from costguard.execution import ExecutionArtifact, ExperimentSpec

ROOT = Path(__file__).resolve().parent.parent
SUITE = ROOT / "examples" / "support_suite"


def spec(name="baseline") -> ExperimentSpec:
    return ExperimentSpec.model_validate_json((ROOT / "examples" / f"experiment_{name}.json").read_text())


class VerifyTests(unittest.TestCase):
    def test_a_fresh_run_matches_its_spec(self):
        artifact = runner.execute_spec(spec())
        self.assertEqual(runner.spec_mismatches(spec(), artifact), [])
        self.assertEqual(artifact.configuration["cases_sha256"], runner.cases_fingerprint(spec()))

    def test_changed_prompts_models_or_cases_are_reported(self):
        artifact = runner.execute_spec(spec())
        edited = spec().model_copy(update={"system_prompt": "Be verbose."})
        self.assertIn("system_prompt differs from the spec", runner.spec_mismatches(edited, artifact))
        other = spec()
        other.cases[0].prompt += " (edited)"
        self.assertIn("cases_sha256 differs from the spec", runner.spec_mismatches(other, artifact))
        self.assertIn("model differs from the spec",
                      runner.spec_mismatches(spec().model_copy(update={"model": "other"}), artifact))
        partial = artifact.model_copy(update={"cases": artifact.cases[:1]})
        self.assertIn("the run's cases are not the spec's cases", runner.spec_mismatches(spec(), partial))
        failed = artifact.model_copy(update={"cases": [artifact.cases[0].model_copy(update={"status": "error"}),
                                                       *artifact.cases[1:]]})
        self.assertTrue(any(r.startswith("cases failed") for r in runner.spec_mismatches(spec(), failed)))

    def test_runs_recorded_before_fingerprints_must_be_measured_again(self):
        recorded = ExecutionArtifact.model_validate_json((SUITE / "measured" / "baseline.json").read_text())
        suite_spec = ExperimentSpec.model_validate_json((SUITE / "baseline.json").read_text())
        self.assertEqual(runner.spec_mismatches(suite_spec, recorded),
                         ["the run does not record cases_sha256; measure it again"])

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.json"
            path.write_text(runner.execute_spec(spec()).model_dump_json())
            base_spec = str(ROOT / "examples" / "experiment_baseline.json")
            self.assertEqual(cli(["verify", "--spec", base_spec, "--artifact", str(path)]), 0)
            cand_spec = str(ROOT / "examples" / "experiment_candidate.json")
            self.assertEqual(cli(["verify", "--spec", cand_spec, "--artifact", str(path)]), 2)


if __name__ == "__main__":
    unittest.main()
