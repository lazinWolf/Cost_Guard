"""The UI shows what CostGuard is doing: the question being asked, each answer as it lands, and what is running."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from costguard import runner
from costguard.execution import ExperimentSpec

ROOT = Path(__file__).resolve().parent.parent
SPEC = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_baseline.json").read_text())


class FakeJobs:
    """Records every update_job call the runner makes."""

    def __init__(self):
        self.state = "running"
        self.updates = []

    def get_job(self, job_id, live=False):
        return {"id": job_id, "state": self.state}

    def update_job(self, job_id, **changes):
        import copy
        self.updates.append(copy.deepcopy(changes))
        if changes.get("state"):
            self.state = changes["state"]

    def import_artifact(self, artifact):
        return "artifact-1", True


class LiveJobTests(unittest.TestCase):
    def test_runner_reports_each_question_before_and_after_asking_it(self):
        jobs = FakeJobs()
        with patch.multiple("costguard.runner.db", get_job=jobs.get_job, update_job=jobs.update_job,
                            import_artifact=jobs.import_artifact):
            runner.execute_job("job-1", SPEC)
        lives = [u["live"] for u in jobs.updates if "live" in u]
        asking = [live["current"]["case_id"] for live in lives if live["current"]]
        self.assertEqual(asking, ["alpha", "bravo", "charlie"])
        final = lives[-1]
        self.assertIsNone(final["current"])
        self.assertEqual([d["case_id"] for d in final["done"]], ["alpha", "bravo", "charlie"])
        first = final["done"][0]
        self.assertEqual((first["status"], first["correct"], first["finish_reason"]), ("ok", True, "stop"))
        self.assertIn("alpha", first["answer"])
        self.assertGreater(first["input_tokens"], 0)
        self.assertEqual(str(sum(d["cost_usd"] for d in final["done"])), final["spent_usd"])
        self.assertEqual(jobs.state, "completed")

    def test_cancel_clears_the_current_question(self):
        jobs = FakeJobs()
        calls = {"n": 0}

        def get_job(job_id, live=False):
            calls["n"] += 1
            return {"id": job_id, "state": "cancelled" if calls["n"] > 3 else "running"}
        with patch.multiple("costguard.runner.db", get_job=get_job, update_job=jobs.update_job,
                            import_artifact=jobs.import_artifact):
            runner.execute_job("job-1", SPEC)
        self.assertIsNone([u["live"] for u in jobs.updates if "live" in u][-1]["current"])


class ReasoningModelTests(unittest.TestCase):
    """Reasoning models can spend the whole output budget thinking: no text, but billed tokens."""

    def _run(self, reply):
        import httpx
        client = httpx.Client(transport=httpx.MockTransport(reply), base_url="http://model")
        return runner.run_case(SPEC, SPEC.cases[0], client)

    def test_an_empty_billed_answer_keeps_its_usage_and_is_marked_cut_off(self):
        import httpx
        case = self._run(lambda request: httpx.Response(200, json={
            "choices": [{"index": 0, "message": {"role": "assistant"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 32, "total_tokens": 38}}))
        call = case.calls[0]
        self.assertEqual((case.status, call.status, call.usage_source), ("ok", "ok", "provider"))
        self.assertEqual((call.input_tokens, call.output_tokens, call.tags["finish_reason"]), (6, 32, "length"))
        self.assertEqual(case.quality_score, 0)

    def test_failed_calls_say_why(self):
        import httpx
        with patch("costguard.providers.time.sleep"):
            case = self._run(lambda request: httpx.Response(429, json={"error": "quota"}))
        self.assertEqual(case.calls[0].tags["error"], "model request failed: HTTP 429")


class WorkOverviewTests(unittest.TestCase):
    RUNS = [{"id": "c", "suite_id": "s", "name": "cand", "provider": "vertex", "model": "m2", "cases": 16,
             "created_at": "2026-12-01T10:05:00"},
            {"id": "b", "suite_id": "s", "name": "base", "provider": "vertex", "model": "m1", "cases": 16,
             "created_at": "2026-12-01T10:00:00"}]

    def step(self, reports=(), investigations=(), jobs=(), runs=None):
        from costguard.web import _work
        return _work(self.RUNS if runs is None else runs, list(reports), list(investigations),
                     {"jobs": list(jobs), "investigations": []})[0]["step"]

    def test_the_next_step_follows_the_workflow(self):
        report = {"id": "r", "suite_id": "s", "status": "fail"}
        self.assertEqual(self.step(runs=self.RUNS[1:])[3], "Run the candidate")
        self.assertEqual(self.step()[3], "Compare")
        self.assertEqual(self.step([report])[2], "/investigations?report_id=r")
        self.assertEqual(self.step([report], [{"id": "i", "report_id": "r", "state": "running"}])[0], "running")
        self.assertEqual(self.step([report], [{"id": "i", "report_id": "r", "state": "completed"}])[3], "Read the findings")
        self.assertEqual(self.step([{**report, "status": "pass"}])[0], "done")
        job = {"id": "j", "suite_id": "s", "name": "x", "provider": "vertex", "model": "m", "progress": 3, "total": 16}
        self.assertIn("3 of 16", self.step(jobs=[job])[1])

    def test_verdict_summary_names_the_reasons_and_headline_numbers(self):
        from costguard.db import _verdict_summary
        summary = _verdict_summary({"policy": {"violations": ["ECSO up 40%"], "unknowns": []}, "reasons": ["2 cases failed"],
                                    "economic": {"outcome_economics": {
                                        "cost_per_successful_task": {"baseline": "1", "candidate": "1.4", "delta_percent": "40", "delta": "0.4"},
                                        "success_rate": {"baseline": "90", "candidate": "80", "delta_percent": "-11.1", "delta": "-10"}}}})
        self.assertEqual(summary["why"], ["ECSO up 40%", "2 cases failed"])
        self.assertEqual(summary["ecso"]["delta_percent"], "40")
        self.assertEqual(summary["success"]["candidate"], "80")


class PageTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": ""}),
                        patch("costguard.web.db.is_db_online", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def test_job_page_says_what_the_run_does_and_streams_answers(self):
        job = {"id": "j" * 36, "state": "running", "progress": 1, "total": 3, "artifact_id": None, "error": None,
               "name": "baseline", "suite_id": "demo-suite", "provider": "simulator", "model": "offline-simulator",
               "created_at": "2026-12-01T10:00:00+00:00",
               "live": {"current": {"case_id": "bravo", "prompt": "bravo", "index": 2, "started_at": 1.0},
                        "done": [{"case_id": "alpha", "answer": "alpha", "correct": True}], "spent_usd": "0.0000078"}}
        with patch("costguard.web.db.get_job", return_value=job), \
                patch("costguard.web.db.get_job_spec", return_value=SPEC.model_dump(mode="json")):
            page = self.client.get(f"/jobs/{job['id']}").text
        for text in ("What this run does", "Sends <strong>3 questions</strong>", "simulator/offline-simulator",
                     "the offline simulator: no real model is called", "Instructions sent with every question",
                     "Answers so far", '"case_id": "bravo"'):
            self.assertIn(text, page)

    def test_every_page_carries_the_activity_bar_except_login(self):
        self.assertIn('id="activity"', self.client.get("/").text)
        with patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": "pw-for-test"}):
            self.assertNotIn('id="activity"', self.client.get("/login").text)

    def test_home_shows_what_each_suite_is_at(self):
        with patch("costguard.web.db.get_dashboard_summary", return_value={}), \
                patch("costguard.web.db.list_artifacts", return_value=WorkOverviewTests.RUNS), \
                patch("costguard.web.db.list_comparisons", return_value=[]), \
                patch("costguard.web.db.list_investigations", return_value=[]), \
                patch("costguard.web.db.list_active", return_value={"jobs": [], "investigations": []}):
            page = self.client.get("/").text
        for text in ("What CostGuard is working on", "Suite <code>s</code>", "Compare base (baseline) with cand (candidate)",
                     'id="theme-toggle"'):
            self.assertIn(text, page)

    def test_activity_lists_running_work(self):
        active = {"jobs": [{"id": "j1", "state": "running", "progress": 2, "total": 16}], "investigations": []}
        with patch("costguard.api.db.list_active", return_value=active):
            self.assertEqual(self.client.get("/api/v1/activity").json(), active)


if __name__ == "__main__":
    unittest.main()
