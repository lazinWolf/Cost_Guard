# CostGuard

CostGuard is a pre-deployment gate for LLM changes. It measures a workload before and after a
change (a prompt, a model, a retrieval setting), records both runs as **execution artifacts**, and
decides whether the change is acceptable by its **Effective Cost per Successful Outcome (ECSO)**,
not just its cost per call:

```
ECSO = total spend / successful tasks
```

A cheaper model that fails more often can raise ECSO; a pricier prompt that succeeds more often can
lower it. The gate returns one of three verdicts, and **inconclusive is never treated as a pass**:

| Verdict | CLI exit | Meaning |
| --- | --- | --- |
| `pass` | 0 | Evidence is complete and every policy limit holds |
| `fail` | 1 | Evidence is complete and a limit is breached |
| `inconclusive` | 2 | The evidence cannot support a verdict: missing or estimated usage, unpriced models, failed or unscored cases, different case sets or evaluators |

## How the pieces fit

```
measure ──► ExecutionArtifact ──► compare + gate ──► same verdict in:
(runner,              (cases → calls,    (costguard/economics.py,   • CI PR check + comment
 hook in your app,     usage source,      costguard/analysis.py)    • CLI  python -m costguard gate
 costguard measure)    steps, scores)                               • Web UI and REST API
                                                                    • MCP  check_gate tool
                                                                    • Android alerts feed
```

## Status

| Part | State |
| --- | --- |
| Comparison engine, ECSO gate, evidence rules | Tested (unit tests) |
| CLI (`gate`, `measure`, `run`, `import`, …), REST API, web UI, Postgres job queue and runner, LLM investigator, MCP server | Tested end to end on the Compose stack (`tests/e2e.py`, run in CI) |
| PR gate workflow (`.github/workflows/pr-gate.yml`) | Runs on pull requests; locally reproducible with `costguard measure` + `gate` (Quickstart) |
| Offline simulator and its prices | Illustrative. Token counts are exact for the text sent, prices are made up, and no model is called. Output says so |
| RAG Q&A demo (`costguard/rag_qa.py`) | A small lexical retriever over this repo's docs; it is the workload CI measures |
| Android client (`android/`) | Not compiled here or in CI (no Gradle wrapper); see `android/README.md` |
| Kubernetes (`k8s/`) | Deployed to a kind cluster and smoke-tested in CI (`scripts/kind-up.sh` locally); see `k8s/README.md` |
| Google Kubernetes Engine | `k8s/overlays/gke`, deployed from `main` by `cd.yaml` (keyless, Workload Identity Federation); HTTPS with sign-in |
| OpenTelemetry | App → Collector → Jaeger in Compose (`--profile demo`) and Kubernetes; traces at `localhost:16686` |

## Quickstart

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover          # no database or API keys needed
python -m costguard measure --output base.json     # the CI gate, locally: top_k 2 → 6 fails on ECSO
python -m costguard measure --workload examples/workload_top_k6.json --output pr.json
python -m costguard gate --baseline base.json --candidate pr.json \
    --pricing examples/pricing.json --policy examples/policy.json --markdown-output report.md
```

### Full stack (Postgres, API/UI, runner, OpenTelemetry Collector, Jaeger)

```bash
cp .env.example .env
COSTGUARD_DEMO=1 docker compose --profile demo up -d --build --wait
# browse http://localhost:8000 — "Create a demo comparison" runs real jobs on the offline simulator
docker compose --profile demo exec -T app python -m tests.e2e
```

The UI follows the workflow: **Models** (connected providers, the analyst model) → **Run** (a
suite of questions against a model picked from a list, with its list price) → **Compare**
(baseline vs candidate, pass/fail/inconclusive in plain words) → **Investigate** (an analyst
model explains a regression and proposes a prompt you can run and compare in one click).
Paid work (runs, investigations and chat calls on real providers) is rate-limited, see
`costguard/limits.py`; the simulator never is. **What-if prices** re-prices a measured run; **Traces** shows every model call from the web
app and the runner (read from Jaeger).

The app and runner call model providers directly (`costguard/providers.py`); enable one by
setting its key in `.env` (see `.env.example`). Any other OpenAI-compatible endpoint (LiteLLM,
vLLM, your own Bifrost...) is provider `gateway` at `GATEWAY_URL`. To run against Postgres alone:
`docker compose up -d --wait postgres` and
`DATABASE_URL=postgresql+psycopg://costguard:costguard-local@127.0.0.1:55432/costguard alembic upgrade head`.

## Producing evidence

**From your own application.** Record each evaluation case with the hook and write an artifact:

```python
from decimal import Decimal
from costguard.hook import ArtifactRecorder
from costguard.models import PricingCatalog

pricing = PricingCatalog.model_validate_json(open("examples/pricing.json").read())
recorder = ArtifactRecorder(suite_id="support-bot", name="prompt-v2", pricing=pricing)
with recorder.case("refund") as case:
    # ... call your model; record what the provider reported ...
    case.record_call(provider="simulator", model="offline-simulator",
                     input_tokens=812, output_tokens=95, latency_ms=Decimal("640"))
    case.score(Decimal("1"), evaluator="exact-answer:v1")
open("candidate.json", "w").write(recorder.artifact().model_dump_json(indent=2))
```

`costguard.llm.LLMClient().chat_completion(..., recorder=case)` records calls for you, using the
provider's reported usage (or marking it missing).

**Through the runner.** Queue an `ExperimentSpec` (`examples/experiment_*.json`) with
`python -m costguard run spec.json --wait` or `POST /api/v1/jobs`; the runner executes each case
on the spec's provider and saves the artifact.

**Without the queue.** `python -m costguard execute spec.json --output run.json` runs a spec's
cases from this machine (no database, no runner) and writes the artifact for `gate`.

**A worked example on real models.** `examples/support_suite/` is a 16-question support bot
for a fictional app, grounded in a knowledge base in the system prompt and scored by the facts
each answer must state (`expected_facts`, evaluator `facts:v1`). The baseline runs Gemini 3.5
Flash-Lite and the candidate Gemini 3.8 Flash on Vertex AI; `measured/` holds both runs as
recorded on 2026-11-30, so the gate reproduces offline:

```bash
python -m costguard gate --baseline examples/support_suite/measured/baseline.json \
  --candidate examples/support_suite/measured/candidate.json \
  --pricing examples/pricing_vertex.json --policy examples/policy.json   # fail
```

Quality held (16/16 → 15/16; the miss is an answer cut off after reasoning used the token
budget), but cost per request rose 14× and ECSO 15×: $0.00023 → $0.00356 per successful
answer, $23 → $334 a month at 100,000 requests. To measure again (about $0.06 on Vertex):
`VERTEX_PROJECT=<project> python -m costguard execute examples/support_suite/baseline.json --output base.json`.

**This repository's workload.** `python -m costguard measure --output run.json` runs the RAG suite
configured in `costguard.workload.json`.

## Gating

```bash
python -m costguard gate --baseline base.json --candidate candidate.json \
  --pricing examples/pricing.json --policy examples/policy.json \
  --markdown-output report.md          # exit 0 / 1 / 2
```

Policy limits (any subset; at least one is required):

| Field | Limit |
| --- | --- |
| `max_ecso_increase_percent` | Candidate ECSO vs baseline ECSO (e.g. `20` allows 1.2×) |
| `max_candidate_cost_per_successful_task_usd` | Absolute ECSO cap |
| `min_candidate_task_success_rate_percent`, `max_candidate_wasted_spend_percent` | Outcome limits |
| `max_cost_increase_percent`, `max_candidate_cost_per_request_usd`, `max_monthly_cost_usd` | Cost limits |
| `min_candidate_quality_score`, `max_candidate_mean_latency_ms` | Quality and latency |
| `max_candidate_model_calls_per_case`, `…retries…`, `…tool_steps…`, `…agent_steps…` | Behaviour limits |

A case succeeds when its score is at least `success_threshold` (default `0.70`). Outcome limits
are inconclusive while cases are unscored, unless the policy sets `"unscored_tasks": "success"`.

### In CI

`.github/workflows/pr-gate.yml` checks out the base commit and the PR head, runs
`costguard measure` on each, and gates them with the **policy and pricing from the base commit**,
so a pull request cannot relax its own limits. The report goes to the job summary and one updated
PR comment (skipped for fork PRs). Both `fail` and `inconclusive` fail the check. Change
`costguard.workload.json` (for example `top_k`) in a PR to see it work.

That measurement runs on the offline simulator: exact tokens, illustrative prices, no model
quality. For real evidence the same workflow also gates the support suite: a PR that changes the
deployed support-bot configuration (`examples/support_suite/baseline.json`) must commit a run of
it measured on Vertex, which `costguard verify` ties to the spec and the gate compares with the
base's recorded run at Vertex list prices (see `examples/support_suite/README.md`).

## Other surfaces

- **REST API**: OpenAPI at `/docs`. Artifacts, suites, baselines, jobs, comparisons,
  scenarios (re-pricing), investigations, `/api/v1/ready`, and stateless `POST /compare`.
- **Investigator**: `POST /api/v1/investigations` runs a bounded, tool-calling LLM over a saved
  comparison (call and spend limits; its own cost is recorded separately) and may propose an
  experiment you can run and compare from the UI.
- **MCP server** (read-only, stdio): `list_runs`, `get_run`, `list_reports`, `get_report`,
  `compare_saved_runs`, `check_gate`, `inspect_hotspots`, `reprice_saved_run`,
  `list_investigations`, `get_investigation`. The three `list_*` tools return
  `{items, next_cursor}` (`limit` default 50, max 200; pass `next_cursor` back as `cursor`).
  ```bash
  claude mcp add costguard -e DATABASE_URL=postgresql+psycopg://... -- python -m costguard.mcp_server
  ```
- **Observability**: an in-process tracer with W3C `traceparent`/`tracestate` propagation (the incoming sampled flag is echoed
  on responses, but every trace is still recorded locally), span waterfalls at
  `/observability` (the runner's runs and investigations too, read back from Jaeger when
  `JAEGER_QUERY_URL` is set), percentiles, and OTLP/JSON export (`/api/v1/observability/otel`). With
  `OTEL_EXPORTER_OTLP_ENDPOINT` set, finished traces are batched to an OpenTelemetry Collector,
  which forwards them to Jaeger (both in the Compose `demo`/`otel` profiles and in `k8s/`). TTFT is reported only for streamed
  calls; every trace shown comes from a real request (nothing is seeded).
- **Providers** (`costguard/providers.py`, one table for the LLM client, the runner and the
  investigator): OpenAI, Gemini (`GEMINI_API_KEY` or `GOOGLE_API_KEY`), Groq, OpenRouter, Vertex AI
  (no key), Ollama (`OLLAMA_BASE_URL`), any OpenAI-compatible endpoint as `gateway` (`GATEWAY_URL`),
  and the labelled offline simulator, served in-process. Anthropic models are reached through
  OpenRouter or a gateway. Keys are read from `.env` by the CLI, app and
  demos. Reasoning models' hidden reasoning is kept apart from the answer, and answers cut off by
  `max_tokens` are flagged, so an empty reply is never scored as a success. Free tiers are paced per
  provider (`COSTGUARD_MIN_INTERVAL_<PROVIDER>`), and 429s are retried using `Retry-After`. With no
  provider named (CLI, demos, `POST /api/v1/llm/chat`, the Traces page), the labelled
  offline simulator is used, so nothing spends quota by accident.

  ```bash
  python demo_rag.py --provider ollama --model qwen3.5:4b-q4_K_M --pricing examples/pricing_live.json --timeout 300
  python demo_rag.py --provider groq --pricing examples/pricing_live.json --max-tokens 1024
  ```
  Real models are scored by `answer-keywords:v1` (the answer must state the expected facts); the
  simulator by `retrieval-hit:v1`. Set `"provider"`, `"model"` and `"evaluator"` in
  `costguard.workload.json` to gate a real model with `costguard measure`.

## Repository notes

- `demo_rag.py`: the RAG demo behind the paper's §5.1 figures; every figure it prints is computed
  in the run. The comparison in `examples/comparison.json` is gated by `POST /compare` and
  `validate.sh`.
- `docs/`: the course write-ups (research paper, reports, slides). They describe the design and
  the project's goals; where they differ from this README, the code and this README are current.

## License

Apache License 2.0. See [LICENSE](LICENSE).
