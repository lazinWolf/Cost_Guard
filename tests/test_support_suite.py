"""The support-bot suite: fact scoring, local execution, and the measured Vertex evidence it ships with."""

import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from costguard import runner
from costguard.economics import compare_artifacts
from costguard.execution import CaseInput, ExecutionArtifact, ExperimentSpec
from costguard.models import ComparisonPolicy, PricingCatalog

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
SUITE = EXAMPLES / "support_suite"


def load(path: Path):
    return json.loads(path.read_text())


class FactScoringTests(unittest.TestCase):
    def test_score_is_the_fraction_of_facts_present(self):
        case = CaseInput(case_id="c", prompt="p", expected_facts=[["$6", "6 dollars"], ["$60"], ["annual"]])
        self.assertEqual(runner._quality("Plus is $6 a month or $60 a year.", case), (Decimal("0.6667"), "facts:v1"))
        self.assertEqual(runner._quality("It's 6 DOLLARS monthly, $60 ANNUAL.", case)[0], Decimal("1"))
        self.assertEqual(runner._quality("", case)[0], Decimal("0"))

    def test_exact_and_unscored_cases_are_unchanged(self):
        self.assertEqual(runner._quality(" Hello ", CaseInput(case_id="c", prompt="p", expected_text="hello")),
                         (Decimal("1"), "exact:v1"))
        self.assertEqual(runner._quality("x", CaseInput(case_id="c", prompt="p")), (None, None))

    def test_invalid_fact_lists_are_rejected(self):
        for facts in ([], [[]], [["ok", " "]]):
            with self.assertRaises(ValidationError):
                CaseInput(case_id="c", prompt="p", expected_facts=facts)
        with self.assertRaises(ValidationError):
            CaseInput(case_id="c", prompt="p", expected_text="a", expected_facts=[["a"]])


class SupportSuiteTests(unittest.TestCase):
    def test_baseline_and_candidate_differ_only_in_model(self):
        base, cand = (load(SUITE / f"{name}.json") for name in ("baseline", "candidate"))
        for spec in (base, cand):
            ExperimentSpec.model_validate(spec)
        self.assertEqual(base["cases"], cand["cases"])
        self.assertEqual(base["system_prompt"], cand["system_prompt"])
        self.assertNotEqual(base["model"], cand["model"])
        self.assertGreaterEqual(len(base["cases"]), 15)

    def test_execute_spec_runs_every_case_without_the_database(self):
        spec = ExperimentSpec.model_validate(load(SUITE / "baseline.json"))

        def reply(request):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "Plus costs $6 per month or $60 per year."}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 20}})

        with patch.object(runner.providers, "open_client", lambda provider: httpx.Client(
                base_url="http://vertex.test", transport=httpx.MockTransport(reply))):
            artifact = runner.execute_spec(spec)
        self.assertEqual(len(artifact.cases), len(spec.cases))
        self.assertTrue(all(case.status == "ok" and case.evaluator == "facts:v1" for case in artifact.cases))
        self.assertEqual(next(c for c in artifact.cases if c.case_id == "plus-price").quality_score, Decimal("1"))

    def test_measured_vertex_runs_gate_fail(self):
        # Real runs on Vertex AI (2026-11-30): the model upgrade keeps quality but multiplies ECSO.
        base, cand = (ExecutionArtifact.model_validate(load(SUITE / "measured" / f"{n}.json"))
                      for n in ("baseline", "candidate"))
        self.assertTrue(all(call.usage_source == "provider" for case in base.cases + cand.cases
                            for call in case.calls))
        report = compare_artifacts(base, cand, PricingCatalog.model_validate(load(EXAMPLES / "pricing_vertex.json")),
                                   ComparisonPolicy.model_validate(load(EXAMPLES / "policy.json")))
        self.assertEqual(report.status, "fail")
        self.assertTrue(any("ECSO increase" in v for v in report.policy.violations))


if __name__ == "__main__":
    unittest.main()
