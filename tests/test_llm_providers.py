"""Provider behaviour that matters for honest evidence on free tiers and reasoning models."""

import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from costguard import llm, providers
from costguard.config import load_env
from costguard.llm import LLMClient, LLMError
from costguard.rag_qa import score_case


def client_with(handler):
    client = LLMClient()
    original = client._call_openai_compatible
    transport = httpx.MockTransport(handler)
    client._call_openai_compatible = lambda *a, **k: original(*a, **{**k, "transport": transport})
    return client


OK = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 3, "completion_tokens": 1}}


class ProviderTests(unittest.TestCase):
    def test_rate_limits_are_retried_with_retry_after_and_reported(self):
        responses = [httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200, json=OK)]
        client = client_with(lambda request: responses.pop(0))
        with patch.dict(os.environ, {"GROQ_API_KEY": "k", "COSTGUARD_MIN_INTERVAL_GROQ": "0"}), \
                patch("costguard.llm.time.sleep") as sleep:
            resp = client.chat_completion([{"role": "user", "content": "x"}], provider="groq")
        sleep.assert_called_once_with(7.0)
        self.assertEqual((resp.content, resp.rate_limit_retries), ("hi", 1))

    def test_persistent_rate_limit_fails_instead_of_looping(self):
        client = client_with(lambda request: httpx.Response(429))
        with patch.dict(os.environ, {"GROQ_API_KEY": "k", "COSTGUARD_MIN_INTERVAL_GROQ": "0"}), \
                patch("costguard.llm.time.sleep"):
            with self.assertRaisesRegex(LLMError, "rate limited"):
                client.chat_completion([{"role": "user", "content": "x"}], provider="groq",
                                       allow_simulator_fallback=False)

    def test_reasoning_is_kept_out_of_the_answer_and_truncation_is_flagged(self):
        body = {"choices": [{"message": {"content": "", "reasoning": "thinking..."}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 21, "completion_tokens": 200,
                          "completion_tokens_details": {"reasoning_tokens": 200}}}
        client = client_with(lambda request: httpx.Response(200, json=body))
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://x"}):
            resp = client.chat_completion([{"role": "user", "content": "x"}], provider="ollama", model="m")
        self.assertEqual(resp.content, "")
        self.assertFalse(resp.answered)
        self.assertTrue(resp.truncated)
        self.assertEqual((resp.reasoning, resp.reasoning_tokens), ("thinking...", 200))

    def test_streamed_reasoning_counts_for_ttft_but_not_the_answer(self):
        body = "\n".join([
            'data: {"choices":[{"delta":{"reasoning":"hmm"}}]}',
            'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":5}}', "data: [DONE]", ""])
        result = LLMClient()._call_openai_compatible(
            "http://x/v1", None, [llm.LLMMessage("user", "hi")], "m", 0, 16, 5, stream=True,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)))
        self.assertEqual((result.content, result.reasoning), ("ok", "hmm"))
        self.assertIsNotNone(result.ttft_ms)

    def test_key_aliases_and_openrouter(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "g"}, clear=False):
            self.assertEqual(LLMClient._key("gemini"), "g")
        seen = {}

        def handler(request):
            seen.update(url=str(request.url), auth=request.headers.get("authorization"))
            return httpx.Response(200, json=OK)
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "o", "COSTGUARD_MIN_INTERVAL_OPENROUTER": "0"}):
            client_with(handler).chat_completion([{"role": "user", "content": "x"}], provider="openrouter")
        self.assertEqual(seen, {"url": "https://openrouter.ai/api/v1/chat/completions", "auth": "Bearer o"})

    def test_pacer_spaces_calls(self):
        pacer = providers.Pacer()
        with patch.dict(os.environ, {"COSTGUARD_MIN_INTERVAL_GEMINI": "5"}), \
                patch("costguard.llm.time.sleep") as sleep, patch("costguard.llm.time.monotonic", return_value=100.0):
            pacer.wait("gemini")
            pacer.wait("gemini")
        sleep.assert_called_once_with(5.0)


class EnvAndEvaluatorTests(unittest.TestCase):
    def test_env_file_never_overrides_and_can_be_disabled(self):
        path = Path(tempfile.mkdtemp()) / ".env"
        path.write_text('# c\nCG_TEST_A="one"\nexport CG_TEST_B=two\nCG_TEST_C=from-file\n')
        with patch.dict(os.environ, {"CG_TEST_C": "shell", "COSTGUARD_NO_DOTENV": "0"}):
            self.assertEqual(sorted(load_env(path)), ["CG_TEST_A", "CG_TEST_B"])
            self.assertEqual((os.environ["CG_TEST_A"], os.environ["CG_TEST_C"]), ("one", "shell"))
            os.environ.pop("CG_TEST_A"), os.environ.pop("CG_TEST_B")
        with patch.dict(os.environ, {"COSTGUARD_NO_DOTENV": "1"}):
            self.assertEqual(load_env(path), [])

    def test_answer_keywords_score_depends_on_the_answer(self):
        facts = [("pass",), ("fail",), ("inconclusive",)]
        result = {"sources": ["economics.py"], "answer": "It can PASS or fail."}
        self.assertEqual(score_case("answer-keywords", result, "economics.py", facts), Decimal("0.6667"))
        self.assertEqual(score_case("answer-keywords", {**result, "answer": ""}, "economics.py", facts), 0)
        self.assertEqual(score_case("retrieval-hit", {**result, "answer": ""}, "economics.py", facts), 1)


if __name__ == "__main__":
    unittest.main()
