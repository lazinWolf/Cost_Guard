"""Web and API surfaces never invent evidence: empty or unreachable storage gives empty states or errors."""

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import main


class OfflineSurfaceTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("costguard.db.is_db_online", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def test_pages_render_with_banner_and_no_placeholder_records(self):
        for path in ("/", "/reports", "/investigations", "/experiments", "/scenarios", "/observability"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn("Database unavailable", response.text, path)
            for fake in ("demo-report-01", "inv-01", "token inflation", "+500 prompt tokens"):
                self.assertNotIn(fake, response.text, path)

    def test_unknown_records_are_404_not_demo_fixtures(self):
        for path in ("/reports/nope", "/artifacts/nope", "/investigations/nope", "/jobs/nope"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_investigation_request_fails_honestly(self):
        response = self.client.post("/api/v1/investigations", json={"report_id": "x", "question": "why?"})
        self.assertEqual(response.status_code, 503)

    def test_llm_chat_labels_simulation_and_rejects_bad_input(self):
        ok = self.client.post("/api/v1/llm/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                                         "provider": "simulator"})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["simulated"])
        self.assertEqual(self.client.post("/api/v1/llm/chat", json={"messages": []}).status_code, 422)
        for bad in ({"provider": "anthropic"}, {"messages": [{"role": "robot", "content": "hi"}]}):
            body = {"messages": [{"role": "user", "content": "hi"}], **bad}
            self.assertEqual(self.client.post("/api/v1/llm/chat", json=body).status_code, 422, bad)
        self.assertEqual(self.client.get("/api/v1/observability/traces?limit=0").status_code, 422)

    def test_llm_chat_without_provider_never_uses_a_cloud_key(self):
        with patch.dict("os.environ", {"GROQ_API_KEY": "unused", "GEMINI_API_KEY": "unused"}), \
                patch("httpx.Client.post", side_effect=AssertionError("network call")):
            response = self.client.post("/api/v1/llm/chat", json={"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["provider"], "simulator")

    def test_observability_page_renders_with_no_traces(self):
        from costguard.observability import ObservabilityTracer
        with patch("costguard.web.tracer", ObservabilityTracer(max_traces=10, seed_demo=False)):
            response = self.client.get("/observability")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("None", response.text)
        self.assertIn("No traces yet", response.text)


if __name__ == "__main__":
    unittest.main()
