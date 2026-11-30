"""Vertex AI provider: token handling, request shape, usage evidence and explicit selection. No network."""

import json
import os
import unittest
from unittest.mock import MagicMock, patch

import httpx

from costguard import gateway, vertex
from costguard.execution import ExperimentSpec
from costguard.investigation import AnalystSettings, investigate
from costguard.llm import LLMClient, LLMError
from costguard.models import PricingCatalog
from costguard.runner import run_case
from costguard.vertex import TokenSource, VertexAuth, VertexConfig, VertexError, vertex_usage
from tests.test_investigation import evidence

ENV = {"VERTEX_PROJECT": "demo-project", "VERTEX_LOCATION": "global", "COSTGUARD_MIN_INTERVAL_VERTEX": "0"}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TokenTests(unittest.TestCase):
    def test_token_is_cached_until_shortly_before_expiry(self):
        clock, fetch = FakeClock(), MagicMock(side_effect=[("t1", 3600.0), ("t2", 3600.0)])
        source = TokenSource(fetch, clock)
        self.assertEqual((source.token(), source.token()), ("t1", "t1"))
        self.assertEqual(fetch.call_count, 1)
        clock.now += 3600 - vertex.TOKEN_REFRESH_MARGIN_S - 1
        self.assertEqual(source.token(), "t1")
        clock.now += 2
        self.assertEqual(source.token(), "t2")
        self.assertEqual(fetch.call_count, 2)

    def test_concurrent_callers_share_one_fetch(self):
        import threading
        import time
        calls = []

        def slow():
            calls.append(1)
            time.sleep(0.05)
            return "t", 3600.0

        source = TokenSource(slow, FakeClock())
        threads = [threading.Thread(target=source.token) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(calls), 1)

    def test_metadata_server_token_request(self):
        seen = {}

        def get(url, **kwargs):
            seen.update(url=url, headers=kwargs["headers"])
            return httpx.Response(200, json={"access_token": "abc", "expires_in": 3599, "token_type": "Bearer"})

        with patch.dict(os.environ, {}, clear=False), patch("costguard.vertex.httpx.get", get):
            os.environ.pop("GCE_METADATA_HOST", None)
            self.assertEqual(vertex._fetch_token(), ("abc", 3599.0))
        self.assertEqual(seen["url"], "http://metadata.google.internal" + vertex.METADATA_TOKEN_PATH)
        self.assertEqual(seen["headers"], {"Metadata-Flavor": "Google"})

    def test_metadata_refusal_is_an_error_not_a_gcloud_fallback(self):
        with patch("costguard.vertex.httpx.get", return_value=httpx.Response(403)), \
                patch("costguard.vertex._gcloud_token") as gcloud:
            with self.assertRaisesRegex(VertexError, "Workload Identity"):
                vertex._fetch_token()
        gcloud.assert_not_called()

    def test_unreachable_metadata_falls_back_to_gcloud(self):
        with patch("costguard.vertex.httpx.get", side_effect=httpx.ConnectError("no route")), \
                patch("costguard.vertex._gcloud_token", return_value=("local", 900.0)):
            self.assertEqual(vertex._fetch_token(), ("local", 900.0))

    def test_auth_attaches_a_bearer_token(self):
        source = TokenSource(lambda: ("tok", 3600.0), FakeClock())
        seen = []
        transport = httpx.MockTransport(lambda request: seen.append(request.headers["authorization"])
                                        or httpx.Response(200, json={}))
        with httpx.Client(transport=transport, auth=VertexAuth(source)) as client:
            client.post("http://x/y", json={})
        self.assertEqual(seen, ["Bearer tok"])


class ConfigTests(unittest.TestCase):
    def test_url_per_location(self):
        self.assertEqual(
            VertexConfig("p", "global").base_url,
            "https://aiplatform.googleapis.com/v1/projects/p/locations/global/endpoints/openapi")
        self.assertEqual(
            VertexConfig("p", "asia-south1").base_url,
            "https://asia-south1-aiplatform.googleapis.com/v1/projects/p/locations/asia-south1/endpoints/openapi")

    def test_environment(self):
        with patch.dict(os.environ, {"VERTEX_PROJECT": "", "GOOGLE_CLOUD_PROJECT": "from-gcp", "VERTEX_LOCATION": ""}):
            self.assertEqual(VertexConfig.from_env(), VertexConfig("from-gcp", "global"))
        with patch.dict(os.environ, {"VERTEX_PROJECT": "a-b-c", "GOOGLE_CLOUD_PROJECT": "other",
                                     "VERTEX_LOCATION": "asia-south1"}):
            self.assertEqual(VertexConfig.from_env(), VertexConfig("a-b-c", "asia-south1"))

    def test_project_is_required_and_validated(self):
        with patch.dict(os.environ, {"VERTEX_PROJECT": "", "GOOGLE_CLOUD_PROJECT": ""}):
            with self.assertRaisesRegex(VertexError, "VERTEX_PROJECT"):
                VertexConfig.from_env()
        with patch.dict(os.environ, {"VERTEX_PROJECT": "x/../y"}):
            with self.assertRaisesRegex(VertexError, "valid project"):
                VertexConfig.from_env()
        with patch.dict(os.environ, {"VERTEX_PROJECT": "demo-project", "VERTEX_LOCATION": "evil.com/"}):
            with self.assertRaisesRegex(VertexError, "valid location"):
                VertexConfig.from_env()

    def test_publisher_prefix(self):
        self.assertEqual(vertex.vertex_model_id("gemini-3.5-flash-lite"), "google/gemini-3.5-flash-lite")
        self.assertEqual(vertex.vertex_model_id("meta/llama-3.3-70b-instruct-maas"),
                         "meta/llama-3.3-70b-instruct-maas")


class UsageTests(unittest.TestCase):
    def test_plain_usage(self):
        self.assertEqual(vertex_usage({"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}), (2, 1))

    def test_reasoning_tokens_are_billed_output(self):
        usage = {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 52,
                 "completion_tokens_details": {"reasoning_tokens": 44}}
        self.assertEqual(vertex_usage(usage), (7, 45))

    def test_absent_completion_tokens_is_zero_only_when_the_total_proves_it(self):
        usage = {"prompt_tokens": 9, "total_tokens": 29, "completion_tokens_details": {"reasoning_tokens": 20}}
        self.assertEqual(vertex_usage(usage), (9, 20))
        usage["total_tokens"] = 40  # 11 tokens unaccounted for: do not guess
        self.assertEqual(vertex_usage(usage), (None, None))
        self.assertEqual(vertex_usage({"prompt_tokens": 9, "total_tokens": 30}), (None, None))

    def test_unreconciled_or_missing_usage_is_missing(self):
        self.assertEqual(vertex_usage({"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 9}), (None, None))
        self.assertEqual(vertex_usage({"completion_tokens": 1, "total_tokens": 3}), (None, None))
        self.assertEqual(vertex_usage({}), (None, None))
        self.assertEqual(vertex_usage(None), (None, None))
        self.assertEqual(vertex_usage({"prompt_tokens": True, "completion_tokens": 1, "total_tokens": 2}), (None, None))

    def test_without_a_total_only_a_plain_count_is_trusted(self):
        self.assertEqual(vertex_usage({"prompt_tokens": 2, "completion_tokens": 1}), (2, 1))
        self.assertEqual(vertex_usage({"prompt_tokens": 2, "completion_tokens": 1,
                                       "completion_tokens_details": {"reasoning_tokens": 5}}), (None, None))

    def test_error_bodies_can_be_lists(self):
        body = [{"error": {"code": 404, "status": "NOT_FOUND", "message": "model not found in location"}}]
        self.assertEqual(vertex.error_detail(body), "NOT_FOUND: model not found in location")
        self.assertEqual(vertex.error_detail(body[0]), "NOT_FOUND: model not found in location")
        self.assertIsNone(vertex.error_detail([]))
        self.assertIsNone(vertex.error_detail("nope"))


def vertex_client(handler, pricing=None):
    client = LLMClient(pricing)
    original = client._call_openai_compatible
    transport = httpx.MockTransport(handler)
    client._call_openai_compatible = lambda *a, **k: original(*a, **{**k, "transport": transport})
    return client


MESSAGES = [{"role": "user", "content": "hi"}]


class LLMClientTests(unittest.TestCase):
    def test_request_shape_and_cost(self):
        seen = {}

        def handler(request):
            seen.update(url=str(request.url), auth=request.headers["authorization"], body=json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                                             "usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                                                       "total_tokens": 1100}})

        pricing = PricingCatalog.model_validate({"version": "t", "entries": [
            {"provider": "vertex", "model": "gemini-3.5-flash-lite",
             "input_per_million_usd": 0.30, "output_per_million_usd": 2.50}]})
        with patch.dict(os.environ, {**ENV, "VERTEX_LOCATION": "asia-south1"}), \
                patch("costguard.llm.vertex_tokens.token", return_value="tok"):
            resp = vertex_client(handler, pricing).chat_completion(MESSAGES, provider="vertex")
        self.assertEqual(seen["url"], "https://asia-south1-aiplatform.googleapis.com/v1/projects/demo-project"
                                      "/locations/asia-south1/endpoints/openapi/chat/completions")
        self.assertEqual(seen["auth"], "Bearer tok")
        self.assertEqual(seen["body"]["model"], "google/gemini-3.5-flash-lite")
        self.assertEqual((resp.provider, resp.model, resp.usage_source, resp.simulated),
                         ("vertex", "gemini-3.5-flash-lite", "provider", False))
        self.assertAlmostEqual(resp.cost_usd, 1000 * 0.30 / 1e6 + 100 * 2.50 / 1e6)

    def test_unpriced_model_has_no_cost(self):
        body = {"choices": [{"message": {"content": "x"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                                                      "total_tokens": 2}}
        with patch.dict(os.environ, ENV), patch("costguard.llm.vertex_tokens.token", return_value="t"):
            resp = vertex_client(lambda r: httpx.Response(200, json=body)).chat_completion(MESSAGES, provider="vertex")
        self.assertIsNone(resp.cost_usd)
        self.assertEqual(resp.usage_source, "provider")

    def test_thinking_model_with_no_completion_count_and_no_message(self):
        body = {"choices": [{"finish_reason": "length"}],
                "usage": {"prompt_tokens": 9, "total_tokens": 29, "completion_tokens_details": {"reasoning_tokens": 20}}}
        with patch.dict(os.environ, ENV), patch("costguard.llm.vertex_tokens.token", return_value="t"):
            resp = vertex_client(lambda r: httpx.Response(200, json=body)).chat_completion(
                MESSAGES, provider="vertex", model="gemini-3.8-flash")
        self.assertEqual((resp.prompt_tokens, resp.completion_tokens, resp.reasoning_tokens), (9, 20, 20))
        self.assertTrue(resp.truncated)
        self.assertFalse(resp.answered)

    def test_unreconciled_usage_is_missing_not_estimated(self):
        body = {"choices": [{"message": {"content": "x"}}], "usage": {"prompt_tokens": 9, "total_tokens": 99}}
        with patch.dict(os.environ, ENV), patch("costguard.llm.vertex_tokens.token", return_value="t"):
            resp = vertex_client(lambda r: httpx.Response(200, json=body)).chat_completion(MESSAGES, provider="vertex")
        self.assertEqual((resp.usage_source, resp.completion_tokens, resp.cost_usd), ("missing", None, None))

    def test_list_shaped_error_is_reported(self):
        error = [{"error": {"code": 404, "status": "NOT_FOUND", "message": "Publisher Model not found"}}]
        with patch.dict(os.environ, ENV), patch("costguard.llm.vertex_tokens.token", return_value="t"):
            with self.assertRaisesRegex(LLMError, "NOT_FOUND: Publisher Model not found"):
                vertex_client(lambda r: httpx.Response(404, json=error)).chat_completion(
                    MESSAGES, provider="vertex", allow_simulator_fallback=False)

    def test_not_configured_raises_or_falls_back_visibly(self):
        with patch.dict(os.environ, {"VERTEX_PROJECT": "", "GOOGLE_CLOUD_PROJECT": ""}):
            with self.assertRaisesRegex(LLMError, "VERTEX_PROJECT"):
                LLMClient().chat_completion(MESSAGES, provider="vertex", allow_simulator_fallback=False)
            resp = LLMClient().chat_completion(MESSAGES, provider="vertex")
        self.assertTrue(resp.simulated)
        self.assertEqual(resp.requested_provider, "vertex")
        self.assertIn("VERTEX_PROJECT", resp.fallback_reason or "")

    def test_vertex_is_never_selected_implicitly(self):
        with patch.dict(os.environ, ENV):
            for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
                         "OPENROUTER_API_KEY", "OLLAMA_BASE_URL", "GATEWAY_URL"):
                os.environ.pop(name, None)
            self.assertEqual(LLMClient()._resolve(None, None), ("simulator", "offline-simulator"))
            self.assertEqual(LLMClient()._resolve("vertex", None), ("vertex", "gemini-3.5-flash-lite"))
            self.assertEqual(LLMClient()._resolve("vertex", "gemini-3.8-flash"), ("vertex", "gemini-3.8-flash"))


class RoutingTests(unittest.TestCase):
    def test_targets(self):
        self.assertEqual(gateway.chat_target("vertex", "gemini-3.5-flash-lite"),
                         ("/chat/completions", "google/gemini-3.5-flash-lite"))
        self.assertEqual(gateway.chat_target("groq", "m"), ("/v1/chat/completions", "groq/m"))
        self.assertEqual((gateway.usage_source("vertex"), gateway.usage_source("groq")), ("provider", "gateway"))

    def test_open_client_for_vertex_needs_no_gateway(self):
        with patch.dict(os.environ, {**ENV, "GATEWAY_URL": "http://gw"}):
            with gateway.open_client("vertex") as client:
                self.assertEqual(str(client.base_url).rstrip("/"), VertexConfig("demo-project").base_url)
            with gateway.open_client("groq") as client:
                self.assertEqual(str(client.base_url).rstrip("/"), "http://gw")

    def test_gateway_usage_is_strict(self):
        self.assertEqual(gateway.usage_tokens("groq", {"prompt_tokens": 1, "completion_tokens": 2}), (1, 2))
        self.assertEqual(gateway.usage_tokens("groq", {"prompt_tokens": 1}), (None, None))
        self.assertEqual(gateway.usage_tokens("groq", None), (None, None))


PRICING = {"version": "t", "entries": [{"provider": "vertex", "model": "gemini-3.8-flash",
                                        "input_per_million_usd": 1.5, "output_per_million_usd": 7.5}]}


class RunnerAndInvestigatorTests(unittest.TestCase):
    def test_runner_records_vertex_usage_as_provider_evidence(self):
        spec = ExperimentSpec.model_validate({
            "suite_id": "s", "name": "n", "provider": "vertex", "model": "gemini-3.8-flash",
            "cases": [{"case_id": "one", "prompt": "hello", "expected_text": "hello"}], "pricing": PRICING})
        seen = {}

        def handler(request):
            seen.update(path=request.url.path, body=json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 52,
                          "completion_tokens_details": {"reasoning_tokens": 44}}})

        with httpx.Client(base_url=VertexConfig("p").base_url, transport=httpx.MockTransport(handler)) as client:
            case = run_case(spec, spec.cases[0], client)
        self.assertTrue(seen["path"].endswith("/endpoints/openapi/chat/completions"))
        self.assertEqual(seen["body"]["model"], "google/gemini-3.8-flash")
        call = case.calls[0]
        self.assertEqual((call.usage_source, call.input_tokens, call.output_tokens), ("provider", 7, 45))
        self.assertEqual(call.provider, "vertex")

    def test_runner_marks_unreconciled_vertex_usage_missing(self):
        spec = ExperimentSpec.model_validate({
            "suite_id": "s", "name": "n", "provider": "vertex", "model": "gemini-3.8-flash",
            "cases": [{"case_id": "one", "prompt": "hello"}], "pricing": PRICING})
        body = {"choices": [{"message": {"content": "hello"}}], "usage": {"prompt_tokens": 7, "total_tokens": 99}}
        with httpx.Client(base_url="http://v", transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=body))) as client:
            case = run_case(spec, spec.cases[0], client)
        self.assertEqual((case.calls[0].usage_source, case.calls[0].input_tokens), ("missing", None))

    def test_investigator_uses_vertex_model_id_and_billed_output(self):
        settings = AnalystSettings(provider="vertex", model="gemini-3.8-flash", pricing_version="t",
                                   input_per_million_usd=1, output_per_million_usd=2, max_calls=1)
        seen = {}

        def handler(request):
            seen.update(path=request.url.path, model=json.loads(request.content)["model"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "total_tokens": 600,
                          "completion_tokens_details": {"reasoning_tokens": 500}}})

        with httpx.Client(base_url=VertexConfig("p").base_url, transport=httpx.MockTransport(handler)) as client:
            result = investigate("Find costs", settings, evidence(), client)
        self.assertTrue(seen["path"].endswith("/chat/completions"))
        self.assertEqual(seen["model"], "google/gemini-3.8-flash")
        self.assertEqual((result["calls"][0]["input_tokens"], result["calls"][0]["output_tokens"]), (100, 500))
        self.assertTrue(result["cost_known"])


if __name__ == "__main__":
    unittest.main()
