"""The UI offers only providers this deployment can reach, and pre-fills a runnable example."""

import json
import os
import unittest
from unittest.mock import patch

from costguard import web
from costguard.llm import LLMClient

CLEAR = {name: "" for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
                               "OPENROUTER_API_KEY", "OLLAMA_BASE_URL", "GATEWAY_URL", "VERTEX_PROJECT",
                               "GOOGLE_CLOUD_PROJECT")}


class ConfiguredProviderTests(unittest.TestCase):
    def test_nothing_configured_offers_only_the_simulator(self):
        with patch.dict(os.environ, CLEAR):
            self.assertEqual(LLMClient.configured_providers(), ["simulator"])
            self.assertEqual(json.loads(web._example_spec())["provider"], "costguard-mock")

    def test_gke_shape_offers_vertex_and_prefills_it(self):
        with patch.dict(os.environ, {**CLEAR, "VERTEX_PROJECT": "costguard-13c409"}):
            self.assertEqual(LLMClient.configured_providers(), ["simulator", "vertex"])
            spec = json.loads(web._example_spec())
            self.assertEqual(spec["provider"], "vertex")
            self.assertEqual(spec["suite_id"], "support-bot")
            self.assertIn("vertex", json.loads(web._example_pricing())["entries"][0]["provider"])

    def test_keys_and_gateway_are_listed_when_set(self):
        with patch.dict(os.environ, {**CLEAR, "GROQ_API_KEY": "k", "GATEWAY_URL": "http://bifrost:8080"}):
            self.assertEqual(LLMClient.configured_providers(), ["simulator", "groq", "gateway"])


if __name__ == "__main__":
    unittest.main()
