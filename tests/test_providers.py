"""One provider table for every caller: routing, the in-process simulator, pacing and retries."""

import json
import os
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from costguard import providers, runner, simulator
from costguard.economics import compare_artifacts
from costguard.execution import ExperimentSpec
from costguard.models import ComparisonPolicy
from costguard.vertex import VertexConfig

ROOT = Path(__file__).resolve().parent.parent
CLEAR = {name: "" for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
                               "OPENROUTER_API_KEY", "OLLAMA_BASE_URL", "GATEWAY_URL", "GATEWAY_API_KEY",
                               "VERTEX_PROJECT", "GOOGLE_CLOUD_PROJECT")}


def demo_spec(name: str) -> ExperimentSpec:
    return ExperimentSpec.model_validate_json((ROOT / "examples" / f"experiment_{name}.json").read_text())


class RoutingTests(unittest.TestCase):
    def test_each_provider_is_reached_directly(self):
        env = {**CLEAR, "GROQ_API_KEY": "k", "VERTEX_PROJECT": "demo-project",
               "GATEWAY_URL": "http://gw:4000/", "OLLAMA_BASE_URL": "http://ollama:11434"}
        with patch.dict(os.environ, env):
            groq = providers.endpoint("groq")
            self.assertEqual(groq.base_url, "https://api.groq.com/openai/v1")
            self.assertEqual(groq.headers["Authorization"], "Bearer k")
            self.assertEqual(providers.endpoint("vertex").base_url, VertexConfig("demo-project").base_url)
            self.assertIsNotNone(providers.endpoint("vertex").auth)
            self.assertEqual(providers.endpoint("gateway").base_url, "http://gw:4000/v1")
            self.assertEqual(providers.endpoint("gateway").headers, {})
            self.assertEqual(providers.endpoint("ollama").base_url, "http://ollama:11434/v1")
            self.assertEqual(providers.configured(), ["simulator", "groq", "vertex", "ollama", "gateway"])

    def test_missing_or_unknown_providers_name_the_setting_not_a_value(self):
        with patch.dict(os.environ, CLEAR):
            for provider, message in (("groq", "GROQ_API_KEY is not set"), ("gateway", "GATEWAY_URL is not set"),
                                      ("vertex", "VERTEX_PROJECT"), ("costguard-mock", "unknown provider"),
                                      ("anthropic", "openrouter")):
                with self.assertRaisesRegex(providers.ProviderError, message):
                    providers.endpoint(provider)

    def test_model_ids_and_usage_labels(self):
        self.assertEqual(providers.model_id("vertex", "gemini-3.5-flash-lite"), "google/gemini-3.5-flash-lite")
        self.assertEqual(providers.model_id("openrouter", "anthropic/claude-x"), "anthropic/claude-x")
        self.assertEqual([providers.usage_source(p) for p in ("groq", "vertex", "simulator", "gateway")],
                         ["provider", "provider", "provider", "gateway"])

    def test_usage_is_strict(self):
        self.assertEqual(providers.usage_tokens("groq", {"prompt_tokens": 1, "completion_tokens": 2}), (1, 2))
        self.assertEqual(providers.usage_tokens("groq", {"prompt_tokens": 1}), (None, None))
        self.assertEqual(providers.usage_tokens("groq", {"prompt_tokens": True, "completion_tokens": 2}), (None, None))
        self.assertEqual(providers.usage_tokens("groq", None), (None, None))


class PostChatTests(unittest.TestCase):
    def test_rate_limits_are_retried_but_server_errors_are_not(self):
        statuses = iter([429, 429, 200])
        seen = []

        def reply(request):
            seen.append(request.url.path)
            return httpx.Response(next(statuses), headers={"retry-after": "1"}, json={})

        with httpx.Client(base_url="http://p/v1", transport=httpx.MockTransport(reply)) as client, \
                patch("costguard.providers.time.sleep") as sleep:
            self.assertEqual(providers.post_chat(client, "test", {}, timeout=5).status_code, 200)
        self.assertEqual(seen, ["/v1/chat/completions"] * 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 1.0])

        calls = []
        with httpx.Client(base_url="http://p/v1", transport=httpx.MockTransport(
                lambda request: calls.append(1) or httpx.Response(503))) as client:
            self.assertEqual(providers.post_chat(client, "test", {}, timeout=5).status_code, 503)
        self.assertEqual(len(calls), 1)  # a 503 may follow a billed call: never replayed

    def test_rate_limit_retries_are_bounded(self):
        with httpx.Client(base_url="http://p/v1", transport=httpx.MockTransport(
                lambda request: httpx.Response(429))) as client, patch("costguard.providers.time.sleep"):
            self.assertEqual(providers.post_chat(client, "test", {}, timeout=5).status_code, 429)


class SimulatorTests(unittest.TestCase):
    def test_simulator_serves_openai_shaped_responses_in_process(self):
        with providers.open_client("simulator") as client:
            response = providers.post_chat(client, "simulator", {
                "model": "offline-simulator",
                "messages": [{"role": "system", "content": "Answer briefly."},
                             {"role": "user", "content": "alpha"}]}, timeout=5)
        body = response.json()
        self.assertIn("no model was called", body["choices"][0]["message"]["content"])
        self.assertIn("alpha", body["choices"][0]["message"]["content"])
        self.assertEqual(body["usage"]["prompt_tokens"], simulator.sim_tokens("Answer briefly. alpha"))

    def test_max_tokens_cuts_the_answer_off_like_a_provider(self):
        spec = demo_spec("baseline")
        spec = spec.model_copy(update={"limits": spec.limits.model_copy(update={"max_output_tokens": 3})})
        case = runner.execute_spec(spec).cases[0]
        tags = case.calls[0].tags
        self.assertEqual(tags["finish_reason"], "length")
        self.assertLessEqual(case.calls[0].output_tokens, 3)
        self.assertTrue(tags["output"].startswith("[offline"))
        full = runner.execute_spec(demo_spec("baseline")).cases[0].calls[0].tags
        self.assertEqual(full["finish_reason"], "stop")
        self.assertIn("alpha", full["output"])

    def test_scripted_analyst_calls_tools(self):
        with providers.open_client("simulator") as client:
            body = providers.post_chat(client, "simulator", {
                "model": simulator.SCRIPTED_ANALYST, "messages": [{"role": "user", "content": "Investigate"}]},
                timeout=5).json()
        call = body["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "inspect_comparison")
        self.assertGreater(body["usage"]["completion_tokens"], 0)

    def test_demo_runs_on_the_simulator_and_gates_fail(self):
        base, cand = (runner.execute_spec(demo_spec(name)) for name in ("baseline", "candidate"))
        for artifact in (base, cand):
            self.assertTrue(all(case.status == "ok" and case.quality_score == Decimal("1") for case in artifact.cases))
            self.assertTrue(all(call.provider == "simulator" and call.usage_source == "provider"
                                for case in artifact.cases for call in case.calls))
        report = compare_artifacts(base, cand, demo_spec("baseline").pricing,
                                   ComparisonPolicy(max_cost_increase_percent=10, min_candidate_quality_score=1))
        self.assertEqual(report.status, "fail")
        self.assertEqual(report.economic.quality_score.delta, 0)


class ApiTests(unittest.TestCase):
    def test_unknown_providers_are_rejected_when_submitted(self):
        from fastapi.testclient import TestClient
        from main import app
        spec = json.loads((ROOT / "examples" / "experiment_baseline.json").read_text())
        spec["provider"] = spec["pricing"]["entries"][0]["provider"] = "costguard-mock"
        with patch.dict(os.environ, {"COSTGUARD_AUTH_PASSWORD": ""}):
            client = TestClient(app)
            for path in ("/api/v1/jobs", "/api/v1/suites"):
                response = client.post(path, json=spec)
                self.assertEqual(response.status_code, 422, path)
                self.assertIn("unknown provider", response.text)
            self.assertEqual(client.get("/api/v1/gateway").status_code, 404)

    def test_connections_lists_providers_and_suggests_models(self):
        from fastapi.testclient import TestClient
        from main import app
        with patch.dict(os.environ, {**CLEAR, "COSTGUARD_AUTH_PASSWORD": "", "GROQ_API_KEY": "secret-value",
                                     "VERTEX_PROJECT": "demo-project"}):
            page = TestClient(app).get("/connections")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("secret-value", page.text)
        self.assertNotIn("Bifrost", page.text)
        for text in ("GROQ_API_KEY", "groq/openai/gpt-oss-20b", "vertex/gemini-3.8-flash", "simulator/scripted-analyst"):
            self.assertIn(text, page.text)


if __name__ == "__main__":
    unittest.main()
