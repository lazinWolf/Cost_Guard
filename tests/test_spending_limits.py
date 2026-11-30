"""Spending limits on paid model calls (costguard/limits.py)."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from costguard import limits
from costguard.execution import ExperimentSpec

ROOT = Path(__file__).resolve().parent.parent
VERTEX = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_vertex.json").read_text())
SIMULATED = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_baseline.json").read_text())
QUIET = {"active_jobs": 0, "recent_jobs": 0, "recent_investigations": 0}


def spec_json(spec, **changes):
    data = spec.model_dump(mode="json")
    data.update(changes)
    return data


class RunLimitTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.created = patch("costguard.api.db.create_job", return_value="job-1")
        self.created.start()
        self.addCleanup(self.created.stop)

    def post(self, data, counts=QUIET):
        with patch("costguard.db.count_paid_work", return_value=counts) as counted:
            return self.client.post("/api/v1/jobs", json=data), counted

    def test_paid_run_within_limits_is_queued(self):
        response, _ = self.post(spec_json(VERTEX))
        self.assertEqual(response.status_code, 200, response.text)

    def test_too_many_questions_is_refused_before_touching_the_queue(self):
        cases = [{"case_id": f"c{i}", "prompt": "q"} for i in range(51)]
        response, counted = self.post(spec_json(VERTEX, cases=cases))
        self.assertEqual(response.status_code, 422)
        self.assertIn("at most 50 questions", response.json()["detail"])
        counted.assert_not_called()

    def test_output_token_cap(self):
        data = spec_json(VERTEX)
        data["limits"]["max_output_tokens"] = 8000
        response, _ = self.post(data)
        self.assertEqual(response.status_code, 422)
        self.assertIn("4096 output tokens", response.json()["detail"])

    def test_active_and_hourly_budgets(self):
        response, _ = self.post(spec_json(VERTEX), {**QUIET, "active_jobs": 3})
        self.assertEqual(response.status_code, 429)
        self.assertIn("queued or running", response.json()["detail"])
        response, _ = self.post(spec_json(VERTEX), {**QUIET, "recent_jobs": 20})
        self.assertEqual(response.status_code, 429)
        self.assertIn("last hour", response.json()["detail"])

    def test_simulator_is_never_limited(self):
        cases = [{"case_id": f"c{i}", "prompt": "q"} for i in range(80)]
        response, counted = self.post(spec_json(SIMULATED, cases=cases), {**QUIET, "active_jobs": 99})
        self.assertEqual(response.status_code, 200, response.text)
        counted.assert_not_called()

    def test_zero_turns_a_limit_off(self):
        with patch.dict(os.environ, {"COSTGUARD_MAX_ACTIVE_RUNS": "0"}):
            response, _ = self.post(spec_json(VERTEX), {**QUIET, "active_jobs": 99})
        self.assertEqual(response.status_code, 200, response.text)


class InvestigationAndChatLimitTests(unittest.TestCase):
    def test_paid_investigations_per_hour(self):
        with patch("costguard.db.count_paid_work", return_value={**QUIET, "recent_investigations": 6}):
            with self.assertRaises(Exception) as caught:
                limits.check_investigation("vertex")
            self.assertEqual(caught.exception.status_code, 429)
            limits.check_investigation("simulator")  # free: not limited

    def test_chat_window(self):
        window = limits._Window(seconds=60)
        self.assertTrue(all(window.admit(3, now=t) for t in (0, 1, 2)))
        self.assertFalse(window.admit(3, now=30))
        self.assertTrue(window.admit(3, now=61))  # the first call has left the window

    def test_paid_chat_is_limited_but_simulator_is_not(self):
        client = TestClient(main.app)
        body = {"provider": "groq", "model": "m", "messages": [{"role": "user", "content": "hi"}]}
        with patch.object(limits, "chat_window", limits._Window()), \
                patch.dict(os.environ, {"COSTGUARD_MAX_CHATS_PER_MINUTE": "1"}), \
                patch("costguard.api.default_llm_client.chat_completion") as chat:
            chat.return_value.to_dict.return_value = {"content": "ok"}
            self.assertEqual(client.post("/api/v1/llm/chat", json=body).status_code, 200)
            self.assertEqual(client.post("/api/v1/llm/chat", json=body).status_code, 429)
            simulated = {**body, "provider": "simulator", "model": None}
            self.assertEqual(client.post("/api/v1/llm/chat", json=simulated).status_code, 200)


class TracingNoiseTests(unittest.TestCase):
    def test_status_polling_and_login_page_are_not_traced(self):
        from starlette.requests import Request

        def request(method, path):
            return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})

        self.assertFalse(main._traced(request("GET", "/api/v1/activity")))
        self.assertFalse(main._traced(request("GET", "/login")))
        self.assertTrue(main._traced(request("POST", "/api/v1/jobs")))


if __name__ == "__main__":
    unittest.main()
