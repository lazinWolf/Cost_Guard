"""RAG Q&A and the measured retrieval-depth experiment (top_k=2 vs top_k=8)."""

import unittest

from costguard.rag_qa import RAG_SUITE, CostGuardRAGBot, profile_rag_devops_workload


class RAGPipelineTests(unittest.TestCase):
    def test_rag_bot_retrieves_relevant_context(self):
        result = CostGuardRAGBot().ask("How does CostGuard gate regressions?", top_k=2)
        self.assertEqual(result["retrieved_chunks"], 2)
        self.assertGreater(result["retrieved_tokens"], 0)

    def test_retrieval_depth_experiment_is_measured_and_gated(self):
        profile = profile_rag_devops_workload()
        baseline, candidate, report = profile["baseline"], profile["candidate"], profile["report"]

        # Every case ran and recorded a retrieval step plus a model call with observed usage.
        self.assertEqual(len(baseline.cases), len(RAG_SUITE))
        for case in baseline.cases + candidate.cases:
            self.assertEqual([step.kind for step in case.steps], ["retrieval", "model"])
            self.assertEqual(case.calls[0].usage_source, "provider")
            self.assertEqual(case.evaluator, "retrieval-hit:v1")

        # More context is sent at k=8, so measured cost per request rises.
        base_tokens = sum(c.calls[0].input_tokens for c in baseline.cases)
        cand_tokens = sum(c.calls[0].input_tokens for c in candidate.cases)
        self.assertGreater(cand_tokens, base_tokens)
        self.assertGreater(report.economic.cost_per_request_usd.delta_percent, 0)

        # Retrieval quality can only rise with depth, so the verdict is driven by ECSO.
        self.assertGreaterEqual(report.outcome_economics.candidate.success_rate_percent,
                                report.outcome_economics.baseline.success_rate_percent)
        self.assertIn(report.status, {"pass", "fail"})
        if report.status == "fail":
            self.assertTrue(any("ECSO increase" in v or "cost increase" in v for v in report.policy.violations))


if __name__ == "__main__":
    unittest.main()
