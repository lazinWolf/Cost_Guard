"""
Unit and Integration Tests for:
1. LLMs Working (Unified Engine, Multi-provider, Simulation fallback)
2. Observability (Distributed Traces, OpenTelemetry Spans, Metrics Collector)
3. Economics of Successful Outcomes (ECSO, Wasted Spend, Policy Gating)
"""

import threading
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

import httpx

from costguard.analysis import compare_workloads
from costguard.hook import ArtifactRecorder
from costguard.llm import LLMClient, LLMError, LLMMessage
from costguard.models import ComparisonPolicy, ComparisonRequest, Workload, WorkloadRun, ModelCall, PricingCatalog, ModelPrice
from costguard.observability import ObservabilityTracer, extract_w3c_trace_context
from costguard.rag_qa import CostGuardRAGBot


def make_pricing() -> PricingCatalog:
    return PricingCatalog(
        version="v1",
        entries=[
            ModelPrice(
                provider="test-provider",
                model="test-model",
                input_per_million_usd=Decimal("10"),
                output_per_million_usd=Decimal("20"),
            )
        ],
    )


def make_run(case_id: str, input_tokens: int = 1000, output_tokens: int = 500, quality: str | None = "0.85", status: str = "ok") -> WorkloadRun:
    return WorkloadRun(
        case_id=case_id,
        calls=[
            ModelCall(
                provider="test-provider",
                model="test-model",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        ],
        latency_ms=Decimal("500"),
        quality_score=Decimal(quality) if quality is not None else None,
        status=status,
    )


class LLMWorkingTests(unittest.TestCase):
    def setUp(self):
        self.client = LLMClient()

    def test_offline_simulator_is_labelled_and_never_claims_a_model_call(self):
        messages = [
            LLMMessage(role="system", content="You are CostGuard AI assistant."),
            LLMMessage(role="user", content="How does CostGuard gate economic regressions in CI/CD?"),
        ]
        resp = self.client.chat_completion(messages=messages, provider="simulator")

        self.assertTrue(resp.simulated)
        self.assertEqual(resp.provider, "simulator")
        self.assertIn("no model was called", resp.content)
        self.assertEqual(resp.usage_source, "provider")
        self.assertGreater(resp.prompt_tokens, 0)
        self.assertIsNone(resp.ttft_ms)        # only measured on streamed calls
        self.assertIsNone(resp.cost_usd)       # no pricing catalog supplied
        self.assertIsNotNone(resp.trace_id)

    def test_live_usage_cost_and_failure_fallback(self):
        pricing = PricingCatalog.model_validate({"version": "t", "entries": [
            {"provider": "openai", "model": "m", "input_per_million_usd": 10, "output_per_million_usd": 20}]})
        client = LLMClient(pricing=pricing)
        ok = httpx.MockTransport(lambda request: httpx.Response(200, json={
            "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500}}))
        original = client._call_openai_compatible
        client._call_openai_compatible = lambda *a, **k: original(*a, **{**k, "transport": ok})
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}):
            resp = client.chat_completion([{"role": "user", "content": "x"}], provider="openai", model="m")
        self.assertFalse(resp.simulated)
        self.assertEqual((resp.prompt_tokens, resp.completion_tokens), (1000, 500))
        self.assertAlmostEqual(resp.cost_usd, 0.02)  # 1000*$10/M + 500*$20/M

        failing = httpx.MockTransport(lambda request: httpx.Response(500))
        client._call_openai_compatible = lambda *a, **k: original(*a, **{**k, "transport": failing})
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test"}):
            fallback = client.chat_completion([{"role": "user", "content": "x"}], provider="openai", model="m")
            with self.assertRaises(LLMError):
                client.chat_completion([{"role": "user", "content": "x"}], provider="openai", model="m",
                                       allow_simulator_fallback=False)
        self.assertTrue(fallback.simulated)
        self.assertEqual(fallback.requested_provider, "openai")
        self.assertIn("500", fallback.fallback_reason)

    def test_streaming_measures_ttft_and_reads_final_usage(self):
        body = "\n".join([
            'data: {"choices":[{"delta":{"content":"Hel"}}]}',
            'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}',
            "data: [DONE]", ""])
        transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
        result = LLMClient()._call_openai_compatible("http://x/v1", "k", [LLMMessage("user", "hi")],
                                                      "m", 0.2, 16, 5, stream=True, transport=transport)
        self.assertEqual(result.content, "Hello")
        self.assertEqual((result.prompt_tokens, result.completion_tokens), (7, 2))
        self.assertIsNotNone(result.ttft_ms)

    def test_recorder_turns_calls_into_gateable_evidence(self):
        recorder = ArtifactRecorder(suite_id="s", name="n", pricing=PricingCatalog.model_validate(
            {"version": "t", "entries": [{"provider": "simulator", "model": "offline-simulator",
                                          "input_per_million_usd": 1, "output_per_million_usd": 1}]}))
        with recorder.case("c1") as case:
            self.client.chat_completion([{"role": "user", "content": "hello there"}],
                                        provider="simulator", recorder=case)
        artifact = recorder.artifact()
        call = artifact.cases[0].calls[0]
        self.assertEqual((call.provider, call.usage_source), ("simulator", "provider"))
        self.assertGreater(call.input_tokens, 0)

    def test_rag_bot_integrates_with_llm(self):
        bot = CostGuardRAGBot()
        res = bot.ask("What are valid step kinds in execution traces?", top_k=2)

        self.assertEqual(res["retrieved_chunks"], 2)
        self.assertIn("answer", res)
        self.assertIn("llm_telemetry", res)
        self.assertIsNotNone(res["trace_id"])


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tracer = ObservabilityTracer(max_traces=50, seed_demo=False)

    def test_trace_and_nested_span_hierarchy(self):
        with self.tracer.start_trace("parent_task_flow") as trace:
            with self.tracer.start_span("retrieval_step", kind="retrieval") as s_ret:
                s_ret.set_attribute("docs_count", 4)

            with self.tracer.start_span("llm_inference_step", kind="llm") as s_llm:
                s_llm.set_attribute("tokens", 250)
                s_llm.set_attribute("ttft_ms", 18.5)

        self.assertEqual(len(trace.spans), 2)
        self.assertEqual(trace.spans[0].name, "retrieval_step")
        self.assertEqual(trace.spans[0].kind, "retrieval")
        self.assertEqual(trace.spans[1].name, "llm_inference_step")
        self.assertEqual(trace.spans[1].kind, "llm")
        self.assertEqual(trace.status, "ok")
        self.assertGreater(trace.latency_ms, 0)

    def test_metrics_collector_aggregates_telemetry(self):
        with self.tracer.start_trace("test_run_1"):
            with self.tracer.start_span("llm_span_1", kind="llm", attributes={"prompt_tokens": 100, "completion_tokens": 50, "ttft_ms": 20.0}):
                pass

        metrics = self.tracer.get_metrics()
        self.assertGreaterEqual(metrics["total_traces"], 1)
        self.assertGreaterEqual(metrics["total_tokens"], 150)
        self.assertGreater(metrics["avg_ttft_ms"], 0)
        self.assertIn("llm", metrics["spans_by_kind"])

    def test_export_is_valid_otlp_json(self):
        with self.tracer.start_trace("t"):
            with self.tracer.start_span("root", kind="workflow"):
                with self.tracer.start_span("call", kind="llm", attributes={"prompt_tokens": 3, "simulated": True}):
                    pass
        spans = self.tracer.export_otel()["resourceSpans"][0]["scopeSpans"][0]["spans"]
        root, call = spans
        for span in spans:
            self.assertRegex(span["traceId"], r"^[0-9a-f]{32}$")
            self.assertRegex(span["spanId"], r"^[0-9a-f]{16}$")
            self.assertIsInstance(span["startTimeUnixNano"], str)
        self.assertNotIn("parentSpanId", root)
        self.assertEqual(call["parentSpanId"], root["spanId"])
        self.assertEqual(call["kind"], 3)  # SPAN_KIND_CLIENT
        attrs = {a["key"]: a["value"] for a in call["attributes"]}
        self.assertEqual(attrs["prompt_tokens"], {"intValue": "3"})
        self.assertEqual(attrs["simulated"], {"boolValue": True})

    def test_no_demo_traces_or_invented_metrics_outside_demo_mode(self):
        metrics = ObservabilityTracer(seed_demo=False).get_metrics()
        self.assertEqual(metrics["total_traces"], 0)
        self.assertIsNone(metrics["avg_ttft_ms"])
        self.assertIsNone(metrics["tokens_per_second"])
        self.assertEqual(ObservabilityTracer(seed_demo=True).get_metrics()["synthetic_traces"], 2)

    def test_throughput_excludes_ttft_and_simulated_calls(self):
        tracer_ = ObservabilityTracer(seed_demo=False)
        with tracer_.start_trace("t"):
            with tracer_.start_span("real", kind="llm", attributes={"completion_tokens": 60, "ttft_ms": 7000.0}) as real:
                pass
            with tracer_.start_span("sim", kind="llm", attributes={"completion_tokens": 10_000, "simulated": True}) as sim:
                pass
        real.latency_ms, sim.latency_ms = 8000.0, 0.5   # 1 s of generation after a 7 s first token
        tracer_._cached_metrics = None
        metrics = tracer_.get_metrics()
        self.assertEqual(metrics["tokens_per_second"], 60.0)
        self.assertEqual(metrics["avg_ttft_ms"], 7000.0)

    def test_otlp_push_batches_on_one_thread(self):
        tracer_ = ObservabilityTracer(seed_demo=False)
        batches, threads = [], set()

        def fake_export(endpoint=None, traces=None):
            batches.append(len(traces))
            threads.add(threading.current_thread().name)
            return True

        with patch.dict("os.environ", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"}), \
                patch.object(tracer_, "export_to_otlp", side_effect=fake_export):
            for i in range(20):
                with tracer_.start_trace(f"t{i}"):
                    pass
            deadline = time.time() + 5
            while sum(batches) < 20 and time.time() < deadline:
                time.sleep(0.05)
        self.assertEqual(sum(batches), 20)
        self.assertLess(len(batches), 20)          # batched, not one request per trace
        self.assertEqual(threads, {"otlp-exporter"})
        self.assertEqual(tracer_.get_metrics()["otlp_export"]["exported"], 20)

    def test_percentiles_use_nearest_rank(self):
        tracer_ = ObservabilityTracer(seed_demo=False)
        for latency in (450.0, 1150.0):
            with tracer_.start_trace("t") as trace:
                pass
            trace.latency_ms = latency
        tracer_._cached_metrics = None
        metrics = tracer_.get_metrics()
        self.assertEqual((metrics["p50_latency_ms"], metrics["p95_latency_ms"]), (450.0, 1150.0))

    def test_w3c_traceparent_is_validated_and_joined(self):
        good = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        self.assertEqual(extract_w3c_trace_context({"traceparent": good}),
                         ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"))
        for bad in ("00-zz-yy-01", "00-" + "0" * 32 + "-00f067aa0ba902b7-01", "garbage"):
            self.assertEqual(extract_w3c_trace_context({"traceparent": bad}), (None, None))
        tracer_ = ObservabilityTracer(seed_demo=False)
        with tracer_.start_trace("t", trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
                                 remote_parent_span_id="00f067aa0ba902b7") as trace:
            with tracer_.start_span("s") as span:
                pass
        self.assertEqual(trace.trace_id, "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(span.parent_span_id, "00f067aa0ba902b7")


class OutcomeEconomicsTests(unittest.TestCase):
    def test_calculates_cost_per_task_and_ecso(self):
        pricing = make_pricing()
        baseline = Workload(
            name="base-workload",
            runs=[
                make_run("case-1", 1000, 500, quality="0.90", status="ok"),
                make_run("case-2", 1000, 500, quality="0.85", status="ok"),
            ],
        )
        # Candidate has 1 failed task (status="error") and 1 passed task
        candidate = Workload(
            name="cand-workload",
            runs=[
                make_run("case-1", 1200, 500, quality="0.92", status="ok"),
                make_run("case-2", 1200, 500, quality="0.20", status="error"),
            ],
        )

        req = ComparisonRequest(
            baseline=baseline,
            candidate=candidate,
            pricing=pricing,
        )
        report = compare_workloads(req)
        out = report.outcome_economics

        self.assertIsNotNone(out)
        self.assertEqual(out.baseline.total_tasks, 2)
        self.assertEqual(out.baseline.successful_tasks, 2)
        self.assertEqual(out.baseline.success_rate_percent, Decimal("100.00"))
        self.assertEqual(out.baseline.wasted_spend_usd, Decimal("0.00000000"))

        # Candidate had 1 failure out of 2 tasks -> 50% success rate
        self.assertEqual(out.candidate.total_tasks, 2)
        self.assertEqual(out.candidate.successful_tasks, 1)
        self.assertEqual(out.candidate.failed_tasks, 1)
        self.assertEqual(out.candidate.success_rate_percent, Decimal("50.00"))
        # ECSO = total cost / 1 success = 2x raw cost per task
        self.assertGreater(out.candidate.cost_per_successful_task_usd, out.candidate.cost_per_task_usd)
        self.assertGreater(out.candidate.wasted_spend_usd, Decimal("0"))
        self.assertEqual(out.candidate.wasted_spend_percent, Decimal("50.00"))
        self.assertIn("Candidate unit economics regressed", out.summary)

    def test_policy_gates_on_success_rate_and_wasted_spend(self):
        pricing = make_pricing()
        baseline = Workload(
            name="base",
            runs=[make_run("case-1", 1000, 500, status="ok")],
        )
        candidate = Workload(
            name="cand",
            runs=[make_run("case-1", 1000, 500, status="error")],
        )

        policy = ComparisonPolicy(
            min_candidate_task_success_rate_percent=Decimal("90.0"),
            max_candidate_wasted_spend_percent=Decimal("10.0"),
        )

        req = ComparisonRequest(
            baseline=baseline,
            candidate=candidate,
            pricing=pricing,
            policy=policy,
        )
        report = compare_workloads(req)

        self.assertEqual(report.policy.status, "fail")
        self.assertTrue(any("success rate" in v for v in report.policy.violations))
        self.assertTrue(any("wasted spend" in v for v in report.policy.violations))


if __name__ == "__main__":
    unittest.main()
