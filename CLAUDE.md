# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

CostGuard is a FastAPI service + Python package for pre-deployment economic regression testing of LLM workloads: it compares a baseline vs candidate run, computes cost/latency/quality deltas and "outcome economics" (cost per successful task / ECSO, wasted spend), and gates the result against a policy (pass / fail / inconclusive). It also includes an in-process OpenTelemetry-style tracer, a multi-provider LLM client with an offline simulator, a RAG demo, an MCP server, and an Android client (`android/`, separate Kotlin/Gradle project).

## Commands

```bash
pip install -r requirements.txt

# Run the web app (UI at /, /observability; OpenAPI at /docs)
python -m uvicorn main:app --host 127.0.0.1 --port 8000

# Unit tests (no DB or API keys required)
python -m unittest discover -v
python -m unittest tests.test_execution -v                         # one module
python -m unittest tests.test_execution.ClassName.test_method -v   # one test

# Full stack (Postgres + app + runner + OTel Collector + Jaeger), as CI does; models: offline simulator
cp .env.example .env
COSTGUARD_DEMO=1 docker compose --profile demo up -d --build --wait
docker compose --profile demo exec -T app python -m tests.e2e   # end-to-end (needs the stack)
bash validate.sh                                                 # smoke-checks POST /compare

# DB migrations (Alembic, Postgres via DATABASE_URL)
alembic upgrade head

# CLI (same engine as the API)
python -m costguard gate --baseline B.json --candidate C.json --pricing P.json --policy POL.json
python -m costguard measure --output run.json      # runs costguard.workload.json (what CI gates)
python -m costguard execute SPEC.json --output run.json   # run a spec here, no DB/runner
# also: import | run [--wait] | execute | verify | baseline | report | scenario
# the PR gate, locally: measure, measure --workload examples/workload_top_k6.json, gate
```

Local dev (no full stack): a `.venv` exists; run Postgres alone with `docker compose up -d --wait postgres` and use `DATABASE_URL=postgresql+psycopg://costguard:costguard-local@127.0.0.1:55432/costguard` (host port 55432; the code's default URL points at 5432 with a different password). On Python 3.14 the pinned `psycopg-binary==3.2.9` has no wheel, so it was installed locally as `psycopg[binary]==3.2.13`; Docker/CI use Python 3.12 where the pin works.

`tests/e2e.py` is not picked up by `unittest discover` (no `test_` prefix) and expects the Compose stack at `COSTGUARD_URL` (default `http://app:8000`). Lint and types: `ruff check .` and `mypy` (both clean; `pip install -r requirements-dev.txt`). Kubernetes: `scripts/kind-up.sh` (needs kind + kubectl); manifests are `k8s/base` + `k8s/overlays/{kind,gke}`; GKE deploys go through `scripts/gke-deploy.sh` (substitutes `IMAGE`, creates the DB Secret).

## Architecture

**Two comparison layers.** `costguard/analysis.py` (`compare_workloads`, models in `models.py`: `Workload`/`WorkloadRun`/`ComparisonRequest`/`ComparisonReport`) is the stateless core used by `POST /compare`. `costguard/economics.py` (`compare_artifacts`) operates on the richer `ExecutionArtifact` schema from `execution.py` (cases → calls/steps/charges, `usage_source` = provider/gateway/estimated/missing). It first checks evidence completeness (mismatched suites/case sets, missing usage, unpriced models, failed cases → reasons that make the result inconclusive), then converts cases to `WorkloadRun` and delegates to `compare_workloads`. Changes to cost/outcome math usually belong in `analysis.py`; changes to evidence validity in `economics.py`. Money is `Decimal` throughout.

**Persistence and job queue.** `db.py` holds SQLAlchemy models (Postgres + JSONB) for artifacts, suites, baselines, comparisons, jobs, settings, and investigations, and doubles as a Postgres-backed lease queue (`claim_job`, `claim_investigation`, heartbeats via `update_*`). It also has a 3s in-memory query cache and a DB-online circuit breaker (`is_db_online`) so the web UI degrades instead of hanging when Postgres is down. Schema changes need an Alembic migration in `migrations/versions/`.

**Worker process.** `python -m costguard.runner` (`work_forever`) polls the queue: experiment jobs (`ExperimentSpec`) are executed case by case on the spec's provider (`costguard/providers.py`) producing an `ExecutionArtifact`; investigations (`investigation.py` + `investigation_worker.py`) run a bounded, tool-calling LLM "economic investigator" over a saved comparison and may propose an experiment, which the user explicitly runs/compares via the API. Network calls are deliberately never replayed after a lost lease. Each recorded call keeps the answer (`tags.output`, first 2,000 chars) and `tags.finish_reason` (`length` = cut off by `max_output_tokens`; the simulator honours `max_tokens` too). They live in tags, not new fields, because `Schema` forbids extra fields and the PR gate validates head artifacts with the base engine.

**Entry surfaces sharing the same engine:** `main.py` (FastAPI app, HTTP tracing middleware with W3C `traceparent` propagation, `/health`, `/compare`), `costguard/api.py` (`/api/v1/*` JSON routes), `costguard/web.py` + `templates/` (Jinja server-rendered UI), `costguard/__main__.py` (CLI; `gate` exits 0 pass / 1 fail / 2 inconclusive-or-error), `costguard/mcp_server.py` (read-mostly MCP tools), and `costguard/hook.py` (`ArtifactRecorder`/`CaseRecorder` for apps to record their own artifacts).

**Gate semantics.** `ComparisonPolicy` (models.py) limits are all optional; `has_limits()` must be true for the CLI gate. `max_ecso_increase_percent` is the relative ECSO gate; `success_threshold` (default 0.70) decides success; unscored cases make outcome limits inconclusive unless `unscored_tasks="success"`. ECSO is `None` when there are no successes. Evaluator mismatches between sides, or cases scored on one side only, make any gate inconclusive (one-sided scoring is allowed with `unscored_tasks="success"`). Limits are checked against unrounded values; reports show rounded ones.

**Providers, LLM + observability.** `costguard/providers.py` is the one provider table for every caller (`LLMClient`, runner, investigator): keyed `openai`/`gemini`/`groq`/`openrouter` (`OPENAI_API_KEY`, `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`), `vertex`, `ollama` (`OLLAMA_BASE_URL`), `gateway` (any OpenAI-compatible endpoint at `GATEWAY_URL`, optional `GATEWAY_API_KEY` bearer; usage_source `gateway`) and `simulator` (`costguard/simulator.py`, served in-process through an httpx MockTransport; model `scripted-analyst` is a tool-calling fixture for the demo investigator). `post_chat` paces per provider and retries only 429s, so a recorded call is never replayed. Unknown providers are rejected at submission (API `/jobs`, `/suites`, `/analyst`; CLI `run`). Anthropic via OpenRouter or a gateway. `LLMClient` picks a provider from those env vars, else the labelled `simulator`. **Vertex AI** (`provider="vertex"`, `costguard/vertex.py`) is keyless and never auto-selected: it needs `VERTEX_PROJECT` (or `GOOGLE_CLOUD_PROJECT`) and `VERTEX_LOCATION` (default `global`), calls the OpenAI-compatible endpoint with an OAuth token from the GKE metadata server (Workload Identity) or `gcloud auth print-access-token` locally (cached, thread-safe, no `google-auth`), and sends `google/<model>`. Vertex bills reasoning tokens as output but reports them outside `completion_tokens` (and omits `completion_tokens` when zero), so `vertex_usage` counts output as `total - prompt` only when the provider's totals reconcile exactly and otherwise reports usage missing; error bodies are JSON lists. Prices: `examples/pricing_vertex.json` (cited). `costguard/config.load_env()` reads `.env` at CLI/app/demo entry points (`COSTGUARD_NO_DOTENV=1` disables; `tests/__init__.py` sets it and strips provider vars). `rag_qa.measure_rag` and `POST /api/v1/llm/chat` default to `provider="simulator"`: real providers are always explicit (every UI model choice is a picker fed by `costguard/catalog.py`: connected providers' models with list prices from `examples/pricing*.json`, installed Ollama models; "Other" allows a typed `provider/model`). Reasoning text goes to `LLMResponse.reasoning`, `truncated` flags `finish_reason=length`, free tiers are paced and 429s retried (`rate_limit_retries`, not recorded as workload retries). Usage comes from the provider (or is missing), cost from a `PricingCatalog` (or `None`), TTFT only when `stream=True`; failed calls fall back visibly (`fallback_reason`) or raise `LLMError` with `allow_simulator_fallback=False`. `chat_completion(recorder=case)` records into a `hook.CaseRecorder`. `observability.py` is an in-memory tracer with nearest-rank percentiles, OTLP/JSON export, and push to `OTEL_EXPORTER_OTLP_ENDPOINT` (base URL); it holds only traces of real requests (nothing is seeded). Each process traces its own work (the runner: one trace per run, a span per case and per model call; investigations likewise) and exports it; the Traces page reads every process's traces back from Jaeger via `costguard/trace_store.py` when `JAEGER_QUERY_URL` is set (Compose and k8s set it), merged with the web process's own, and says when it falls back to local only. Spans carry `costguard.process` (`web`/`runner`). Never add invented defaults to metrics or demo fixtures to UI pages: missing data is `None`/empty state.

**Env flags:** `DATABASE_URL`, provider settings (above), `VERTEX_PROJECT`/`VERTEX_LOCATION`, `COSTGUARD_DEMO=1` (enables the demo button: runs and analyst on the offline simulator), `COSTGUARD_AUTH_PASSWORD` (+ optional `COSTGUARD_AUTH_USER`, default admin) turns on sign-in for every route except `/health` and `/api/v1/ready` (`costguard/auth.py`: session cookie from `/login`, or HTTP Basic); unset everywhere except GKE. Provider API keys reach the pods through the optional Secret `costguard-providers` (both deployments `envFrom` it); without it the cluster offers only Vertex AI and the simulator. Spending limits (`costguard/limits.py`) apply to real providers only, never the simulator: `COSTGUARD_MAX_CASES_PER_RUN` (50), `COSTGUARD_MAX_OUTPUT_TOKENS` (4096), `COSTGUARD_MAX_ACTIVE_RUNS` (3), `COSTGUARD_MAX_RUNS_PER_HOUR` (20), `COSTGUARD_MAX_INVESTIGATIONS_PER_HOUR` (6), counted in Postgres so replicas share them, and `COSTGUARD_MAX_CHATS_PER_MINUTE` (10, per process); 0 turns a limit off.

## Other pieces

- `demo_rag.py`: standalone RAG demo (the paper's §5.1 figures; all computed at run time).
- `examples/`: sample comparison request and experiment specs (`validate.sh` asserts `examples/comparison.json` yields policy `fail`). `examples/support_suite/` is the realistic suite (Vertex, `expected_facts` scoring) with measured artifacts that must gate `fail` (`tests/test_support_suite.py`).
- CI: `.github/workflows/ci.yaml` (Compose build → unit tests → e2e → validate.sh); `pr-gate.yml` measures `costguard.workload.json` at the base commit and PR head and gates them with `examples/policy.json`/`pricing.json` from the base, and, when a PR changes `examples/support_suite/baseline.json`, requires a recorded Vertex run of it (`costguard verify`) and gates it against the base's recorded run with `pricing_vertex.json`; `deploy.yaml` validates the rendered manifests with kubeconform and deploys `k8s/overlays/kind` to a kind cluster via `scripts/kind-up.sh` (smoke test: readiness, demo comparison, gate verdict, traces in Jaeger); `cd.yaml` builds to Artifact Registry and deploys to GKE on push to `main` (config in repo variables, auth via Workload Identity Federation); `ci.yaml` also runs ruff and mypy (config in `pyproject.toml`, tools in `requirements-dev.txt`).
- The RAG workload retrieves from a frozen corpus in `examples/rag_corpus/` (snapshot of README, VISION, economics.py, investigation.py; see its SOURCE.txt). Editing the live files does not change the measured workload; refreshing the corpus does, and shifts the paper's §5.1 figures.
- `docs/` contains academic write-ups (research paper, reports, slides), not developer docs.
