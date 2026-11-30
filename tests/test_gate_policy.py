"""The ECSO gate: relative tolerance, success threshold, unscored tasks and CLI exit codes."""

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from costguard.__main__ import main
from costguard.economics import compare_artifacts
from costguard.models import ComparisonPolicy, PricingCatalog
from tests.test_execution import artifact


def scored(name, tokens, scores, evaluator="exact:v1"):
    """An artifact with one case per score (None = unscored)."""
    base = artifact(name, tokens, evaluator=evaluator)
    template = base.cases[0]
    cases = []
    for index, score in enumerate(scores):
        case = template.model_copy(deep=True, update={"case_id": f"case-{index}"})
        case.quality_score = None if score is None else Decimal(str(score))
        case.evaluator = None if score is None else evaluator
        cases.append(case)
    return base.model_copy(update={"cases": cases})


def gate(baseline, candidate, **policy):
    return compare_artifacts(baseline, candidate, baseline.pricing, ComparisonPolicy(**policy))


class RelativeEcsoTests(unittest.TestCase):
    def test_cheaper_but_less_reliable_candidate_fails_relative_ecso(self):
        # Cost per request halves, but only 1 of 4 tasks succeeds: ECSO doubles.
        baseline = scored("base", 1000, [1, 1, 1, 1])
        candidate = scored("cand", 500, [1, 0, 0, 0])
        report = gate(baseline, candidate, max_ecso_increase_percent=20)
        self.assertEqual(report.status, "fail")
        self.assertTrue(any("ECSO increase 100.00%" in v for v in report.policy.violations))
        # A cost-per-request gate alone would have passed the same change.
        self.assertEqual(gate(baseline, candidate, max_cost_increase_percent=20).status, "pass")

    def test_within_tolerance_passes(self):
        baseline = scored("base", 1000, [1, 1, 1, 1])
        candidate = scored("cand", 1100, [1, 1, 1, 1])
        self.assertEqual(gate(baseline, candidate, max_ecso_increase_percent=20).status, "pass")

    def test_candidate_without_successes_fails_and_ecso_is_undefined(self):
        baseline = scored("base", 1000, [1, 1])
        candidate = scored("cand", 1000, [0, 0])
        report = gate(baseline, candidate, max_ecso_increase_percent=20)
        self.assertEqual(report.status, "fail")
        self.assertIsNone(report.outcome_economics.candidate.cost_per_successful_task_usd)
        self.assertIsNone(report.outcome_economics.cost_per_successful_task)

    def test_baseline_without_successes_is_inconclusive(self):
        baseline = scored("base", 1000, [0, 0])
        candidate = scored("cand", 1000, [1, 1])
        self.assertEqual(gate(baseline, candidate, max_ecso_increase_percent=20).status, "inconclusive")


class SuccessEvidenceTests(unittest.TestCase):
    def test_evaluator_mismatch_cannot_pass_outcome_limits(self):
        baseline = scored("base", 1000, [1, 1], evaluator="exact:v1")
        candidate = scored("cand", 1000, [0.1, 0.1], evaluator="other:v1")
        report = gate(baseline, candidate, min_candidate_task_success_rate_percent=90)
        self.assertEqual(report.status, "inconclusive")
        self.assertTrue(any("different evaluator" in reason for reason in report.reasons))

    def test_evaluator_mismatch_is_inconclusive_even_for_cost_only_policy(self):
        baseline = scored("base", 1000, [1, 1], evaluator="exact:v1")
        candidate = scored("cand", 1000, [1, 1], evaluator="other:v1")
        report = gate(baseline, candidate, max_cost_increase_percent=10)
        self.assertEqual(report.status, "inconclusive")
        self.assertTrue(any("different evaluator" in u for u in report.policy.unknowns))

    def test_scored_on_one_side_only_is_inconclusive(self):
        baseline = scored("base", 1000, [None, None])
        candidate = scored("cand", 1000, [1, 1])
        report = gate(baseline, candidate, max_cost_increase_percent=10)
        self.assertEqual(report.status, "inconclusive")
        self.assertTrue(any("one side only" in u for u in report.policy.unknowns))

    def test_ecso_limit_uses_unrounded_costs(self):
        # Costs far below the 1e-8 display precision: rounding would make both ECSOs equal.
        baseline = scored("base", 1, [1, 1])
        candidate = scored("cand", 2, [1, 1])
        pricing = PricingCatalog.model_validate({"version": "tiny", "entries": [{
            "provider": "test", "model": "echo",
            "input_per_million_usd": "0.001", "output_per_million_usd": "0.001"}]})
        report = compare_artifacts(baseline, candidate, pricing,
                                   ComparisonPolicy(max_ecso_increase_percent=20))
        self.assertEqual(report.status, "fail")

    def test_unscored_tasks_make_outcome_limits_unknown(self):
        baseline = scored("base", 1000, [1, 1])
        candidate = scored("cand", 1000, [1, None])
        report = gate(baseline, candidate, max_ecso_increase_percent=20)
        self.assertEqual(report.status, "inconclusive")
        self.assertEqual(report.outcome_economics.candidate.unscored_tasks, 1)

    def test_unscored_tasks_can_be_counted_as_successes_explicitly(self):
        baseline = scored("base", 1000, [1, 1])
        candidate = scored("cand", 1000, [1, None])
        report = gate(baseline, candidate, max_ecso_increase_percent=20, unscored_tasks="success")
        self.assertEqual(report.status, "pass")

    def test_unscored_tasks_do_not_block_cost_only_limits(self):
        baseline = scored("base", 1000, [None, None])
        candidate = scored("cand", 1000, [None, None])
        self.assertEqual(gate(baseline, candidate, max_cost_increase_percent=10).status, "pass")

    def test_success_threshold_is_configurable(self):
        baseline = scored("base", 1000, [0.8, 0.8])
        candidate = scored("cand", 1000, [0.8, 0.8])
        self.assertEqual(gate(baseline, candidate, min_candidate_task_success_rate_percent=100).status, "pass")
        strict = gate(baseline, candidate, min_candidate_task_success_rate_percent=100,
                      success_threshold=Decimal("0.9"))
        self.assertEqual(strict.status, "fail")

    def test_settings_alone_are_not_a_policy(self):
        report = gate(scored("base", 1000, [1]), scored("cand", 1000, [1]), success_threshold=Decimal("0.5"))
        self.assertEqual(report.status, "not_evaluated")


class GateCliTests(unittest.TestCase):
    def run_gate(self, baseline, candidate, policy):
        with tempfile.TemporaryDirectory() as tmp:
            paths = {}
            for name, value in (("baseline", baseline.model_dump(mode="json")),
                                ("candidate", candidate.model_dump(mode="json")),
                                ("pricing", baseline.pricing.model_dump(mode="json")),
                                ("policy", policy)):
                paths[name] = Path(tmp) / f"{name}.json"
                paths[name].write_text(json.dumps(value))
            markdown = Path(tmp) / "summary.md"
            code = main(["gate", *[f"--{key}={value}" for key, value in paths.items()],
                         "--json-output", str(Path(tmp) / "report.json"),
                         "--markdown-output", str(markdown)])
            return code, markdown.read_text() if markdown.exists() else ""

    def test_exit_codes(self):
        good = scored("base", 1000, [1, 1])
        worse = scored("cand", 1000, [1, 0])
        unscored = scored("cand", 1000, [1, None])
        policy = {"max_ecso_increase_percent": 20}
        self.assertEqual(self.run_gate(good, good, policy)[0], 0)
        code, markdown = self.run_gate(good, worse, policy)
        self.assertEqual(code, 1)
        self.assertIn("ECSO (cost per successful task)", markdown)
        self.assertEqual(self.run_gate(good, unscored, policy)[0], 2)

    def test_policy_without_limits_is_rejected(self):
        good = scored("base", 1000, [1])
        self.assertEqual(self.run_gate(good, good, {"success_threshold": 0.5})[0], 2)


if __name__ == "__main__":
    unittest.main()
