"""Pages show what a reviewer needs: the answer and whether it was cut off, the gate policy, known prices."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from costguard import runner
from costguard.execution import ExperimentSpec

ROOT = Path(__file__).resolve().parent.parent


def run(max_tokens=None):
    spec = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_baseline.json").read_text())
    if max_tokens:
        spec = spec.model_copy(update={"limits": spec.limits.model_copy(update={"max_output_tokens": max_tokens})})
    return runner.execute_spec(spec)


class ReadinessPageTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": "", "VERTEX_PROJECT": "demo-project"})
        online = patch("costguard.web.db.is_db_online", return_value=True)
        for patcher in (env, online):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def test_run_page_shows_answers_and_cut_offs(self):
        with patch("costguard.web.db.get_artifact", return_value=run().model_dump(mode="json")):
            page = self.client.get("/artifacts/x").text
        self.assertIn("Request terms: alpha", page)
        self.assertNotIn("cut off", page)
        with patch("costguard.web.db.get_artifact", return_value=run(max_tokens=3).model_dump(mode="json")):
            page = self.client.get("/artifacts/x").text
        self.assertIn("cut off at the output-token limit", page)

    def test_compare_form_defaults_to_the_gate_policy(self):
        with patch("costguard.web.db.list_artifacts", return_value=[]), \
                patch("costguard.web.db.list_comparisons", return_value=[]):
            page = self.client.get("/reports").text
        for field, value in (("threshold", "25"), ("ecso", "20"), ("success", "80")):
            self.assertIn(f'id="{field}" type="number"', page)
            self.assertIn(f'value="{value}"', page)

    def test_known_analyst_prices_are_offered(self):
        with patch("costguard.web.db.get_analyst_settings", return_value=None):
            page = self.client.get("/connections").text
        self.assertIn('value="vertex/gemini-3.5-flash-lite" data-price=\'{"input": 0.3', page)

    def test_traces_page_explains_where_runner_calls_come_from(self):
        with patch("costguard.web.db.is_db_online", return_value=False):
            page = self.client.get("/observability").text
        self.assertIn("Runs and investigations happen in the runner", page)

if __name__ == "__main__":
    unittest.main()
