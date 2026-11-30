"""The UI offers models to pick (not strings to type), plain-language pages, and every process's traces."""

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import main
from costguard import catalog, runner, trace_store
from costguard.execution import ExperimentSpec
from costguard.observability import ObservabilityTracer

ROOT = Path(__file__).resolve().parent.parent
CLEAR = {name: "" for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY",
                               "OPENROUTER_API_KEY", "OLLAMA_BASE_URL", "GATEWAY_URL", "VERTEX_PROJECT",
                               "GOOGLE_CLOUD_PROJECT", "JAEGER_QUERY_URL", "COSTGUARD_AUTH_PASSWORD")}


class CatalogTests(unittest.TestCase):
    def test_connected_providers_offer_priced_models(self):
        with patch.dict(os.environ, {**CLEAR, "VERTEX_PROJECT": "demo-project", "GROQ_API_KEY": "k"}):
            groups = {g["provider"]: g for g in catalog.groups()}
        self.assertEqual(list(groups), ["simulator", "groq", "vertex"])
        vertex = {m["model"]: m["price"] for m in groups["vertex"]["models"]}
        self.assertEqual(vertex["gemini-3.8-flash"]["input"], 1.5)
        self.assertEqual(groups["groq"]["models"][0]["id"], "groq/openai/gpt-oss-20b")
        self.assertEqual(groups["simulator"]["models"][0]["model"], "offline-simulator")

    def test_analyst_purpose_offers_the_scripted_analyst(self):
        with patch.dict(os.environ, CLEAR):
            self.assertEqual(catalog.flat("analyst")[0]["id"], "simulator/scripted-analyst")

    def test_ollama_lists_installed_models_and_survives_being_down(self):
        catalog._OLLAMA_CACHE.clear()
        with patch.dict(os.environ, {**CLEAR, "OLLAMA_BASE_URL": "http://ollama:11434"}), \
                patch("costguard.catalog.httpx.get") as get:
            get.return_value.json.return_value = {"models": [{"name": "qwen3:4b"}]}
            names = [m["model"] for m in catalog.groups()[1]["models"]]
        self.assertIn("qwen3:4b", names)
        catalog._OLLAMA_CACHE.clear()
        with patch.dict(os.environ, {**CLEAR, "OLLAMA_BASE_URL": "http://ollama:11434"}), \
                patch("costguard.catalog.httpx.get", side_effect=__import__("httpx").ConnectError("down")):
            self.assertEqual(catalog._ollama_models(), [])
        catalog._OLLAMA_CACHE.clear()


class RunTraceTests(unittest.TestCase):
    def test_a_run_is_one_trace_with_a_span_per_question_and_model_call(self):
        local = ObservabilityTracer()
        spec = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_baseline.json").read_text())
        with patch("costguard.runner.tracer", local):
            runner.execute_spec(spec)
        trace = local.list_traces(limit=1)[0]
        kinds = [s["kind"] for s in trace["spans"]]
        self.assertEqual(kinds.count("llm"), 3)
        call = next(s for s in trace["spans"] if s["kind"] == "llm")
        self.assertEqual(call["attributes"]["finish_reason"], "stop")
        self.assertAlmostEqual(trace["total_cost_usd"], 0.0000234, places=9)


class JaegerTests(unittest.TestCase):
    JAEGER = {"traceID": "ab" * 16, "processes": {"p1": {"serviceName": "costguard",
                                                         "tags": [{"key": "host.name", "value": "runner-1"}]}},
              "spans": [
                  {"traceID": "ab" * 16, "spanID": "r1", "operationName": "run baseline", "references": [],
                   "startTime": 1_000_000, "duration": 2_000_000, "processID": "p1",
                   "tags": [{"key": "costguard.span_kind", "type": "string", "value": "workflow"}]},
                  {"traceID": "ab" * 16, "spanID": "c1", "operationName": "llm:vertex:m", "processID": "p1",
                   "references": [{"refType": "CHILD_OF", "spanID": "r1"}], "startTime": 1_500_000, "duration": 1_000_000,
                   "tags": [{"key": "costguard.span_kind", "type": "string", "value": "llm"},
                            {"key": "prompt_tokens", "type": "int64", "value": 10},
                            {"key": "cost_usd", "type": "float64", "value": 0.5},
                            {"key": "otel.status_code", "type": "string", "value": "ERROR"}]}]}

    def test_jaeger_traces_are_rebuilt_with_kinds_parents_and_errors(self):
        trace = trace_store.from_jaeger(self.JAEGER).to_dict()
        self.assertEqual(trace["name"], "run baseline")
        self.assertEqual(trace["status"], "error")
        self.assertEqual(trace["latency_ms"], 2000.0)
        call = trace["spans"][1]
        self.assertEqual((call["kind"], call["parent_span_id"], call["offset_ms"]), ("llm", "r1", 500.0))
        self.assertEqual(call["attributes"], {"prompt_tokens": 10, "cost_usd": 0.5, "process": "runner-1"})
        self.assertEqual(trace["metadata"]["process"], "runner-1")

    def test_runner_traces_from_jaeger_appear_next_to_local_ones(self):
        local = ObservabilityTracer()
        with local.start_trace("GET /"):
            pass
        with patch.dict(os.environ, {"JAEGER_QUERY_URL": "http://jaeger:16686"}), \
                patch("costguard.trace_store.tracer", local), \
                patch("costguard.trace_store._get", return_value={"data": [self.JAEGER]}):
            view = trace_store.collected()
        self.assertEqual(view["source"], "jaeger")
        self.assertEqual({t["name"] for t in view["traces"]}, {"GET /", "run baseline"})
        self.assertEqual(view["metrics"]["llm_calls"], 1)

    def test_unreachable_jaeger_falls_back_to_local_and_says_so(self):
        with patch.dict(os.environ, {"JAEGER_QUERY_URL": "http://jaeger:16686"}), \
                patch("costguard.trace_store._get", return_value=None):
            self.assertEqual(trace_store.collected()["source"], "local-jaeger-unreachable")


class PageTests(unittest.TestCase):
    def setUp(self):
        for patcher in (patch.dict(os.environ, {**CLEAR, "VERTEX_PROJECT": "demo-project"}),
                        patch("costguard.web.db.is_db_online", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def test_run_page_is_a_form_with_a_model_picker(self):
        page = self.client.get("/experiments").text
        for text in ('class="model-picker"', 'value="vertex/gemini-3.8-flash"', "Expected facts", "Add a question",
                     "Support bot: 16 customer questions", "Edit as JSON"):
            self.assertIn(text, page)

    def test_every_model_entry_point_uses_the_picker(self):
        for path in ("/experiments", "/connections", "/observability"):
            self.assertIn('class="model-picker"', self.client.get(path).text, path)

    def test_navigation_follows_the_workflow(self):
        page = self.client.get("/").text
        order = [page.index(f">{label}</a>") for label in ("Home", "Models", "Run", "Compare", "Investigate")]
        self.assertEqual(order, sorted(order))
        self.assertIn("How it works", page)

    def test_report_page_leads_with_the_verdict_and_run_names(self):
        from costguard.economics import compare_artifacts
        from costguard.models import ComparisonPolicy
        specs = [ExperimentSpec.model_validate_json((ROOT / "examples" / f"experiment_{n}.json").read_text())
                 for n in ("baseline", "candidate")]
        base, cand = (runner.execute_spec(spec) for spec in specs)
        report = compare_artifacts(base, cand, specs[0].pricing, ComparisonPolicy(max_cost_increase_percent=10))
        saved = {"id": "r" * 36, "report": report.model_dump(mode="json"),
                 "request": {"baseline_id": str(base.artifact_id), "candidate_id": str(cand.artifact_id)}}
        runs = {str(base.artifact_id): base, str(cand.artifact_id): cand}
        with patch("costguard.web.db.is_db_online", return_value=True), \
                patch("costguard.web.db.get_comparison", return_value=saved), \
                patch("costguard.web.db.get_artifact", side_effect=runs.get):
            page = self.client.get("/reports/x").text
        self.assertIn("Fail: the change breaks your limits", page)
        self.assertIn("baseline → candidate-longer-system-prompt", page)
        self.assertIn("simulator/offline-simulator", page)

    def test_answers_page_renders_a_real_run(self):
        spec = ExperimentSpec.model_validate_json((ROOT / "examples" / "experiment_baseline.json").read_text())
        run = runner.execute_spec(spec)
        with patch("costguard.web.db.is_db_online", return_value=True), \
                patch("costguard.web.db.get_artifact", return_value=run), \
                patch("costguard.web.db.get_baseline", return_value=None, create=True):
            response = self.client.get(f"/artifacts/{run.artifact_id}")
        self.assertEqual(response.status_code, 200, response.text[-500:])
        self.assertIn(str(run.artifact_id)[:8], response.text)
        self.assertIn("simulator/offline-simulator", response.text)

    def test_compare_and_what_if_pages_explain_themselves(self):
        self.assertIn("Cost per successful answer may rise by at most", self.client.get("/reports").text)
        self.assertIn("What if prices change?", self.client.get("/scenarios").text)


if __name__ == "__main__":
    unittest.main()
