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

# Full stack (Postgres + app + runner + Bifrost gateway + mock provider), as CI does
cp .env.example .env
COSTGUARD_DEMO=1 docker compose --profile demo up -d --build --wait
docker compose --profile demo exec -T app python -m tests.e2e   # end-to-end (needs the stack)
bash validate.sh                                                 # smoke-checks POST /compare

# DB migrations (Alembic, Postgres via DATABASE_URL)
alembic upgrade head

# CLI (same engine as the API)
python -m costguard gate --baseline B.json --candidate C.json --pricing P.json --policy POL.json
# also: import | run [--wait] | baseline | report | scenario
```

Local dev (no full stack): a `.venv` exists; run Postgres alone with `docker compose up -d --wait postgres` and use `DATABASE_URL=postgresql+psycopg://costguard:costguard-local@127.0.0.1:55432/costguard` (host port 55432; the code's default URL points at 5432 with a different password). On Python 3.14 the pinned `psycopg-binary==3.2.9` has no wheel, so it was installed locally as `psycopg[binary]==3.2.13`; Docker/CI use Python 3.12 where the pin works.

`tests/e2e.py` is not picked up by `unittest discover` (no `test_` prefix) and expects the Compose stack at `COSTGUARD_URL` (default `http://app:8000`). No linter/formatter is configured.

## Architecture

**Two comparison layers.** `costguard/analysis.py` (`compare_workloads`, models in `models.py`: `Workload`/`WorkloadRun`/`ComparisonRequest`/`ComparisonReport`) is the stateless core used by `POST /compare`. `costguard/economics.py` (`compare_artifacts`) operates on the richer `ExecutionArtifact` schema from `execution.py` (cases → calls/steps/charges, `usage_source` = provider/gateway/estimated/missing). It first checks evidence completeness (mismatched suites/case sets, missing usage, unpriced models, failed cases → reasons that make the result inconclusive), then converts cases to `WorkloadRun` and delegates to `compare_workloads`. Changes to cost/outcome math usually belong in `analysis.py`; changes to evidence validity in `economics.py`. Money is `Decimal` throughout.

**Persistence and job queue.** `db.py` holds SQLAlchemy models (Postgres + JSONB) for artifacts, suites, baselines, comparisons, jobs, settings, and investigations, and doubles as a Postgres-backed lease queue (`claim_job`, `claim_investigation`, heartbeats via `update_*`). It also has a 3s in-memory query cache and a DB-online circuit breaker (`is_db_online`) so the web UI degrades instead of hanging when Postgres is down. Schema changes need an Alembic migration in `migrations/versions/`.

**Worker process.** `python -m costguard.runner` (`work_forever`) polls the queue: experiment jobs (`ExperimentSpec`) are executed case by case against an OpenAI-compatible gateway (`GATEWAY_URL`, default Bifrost) producing an `ExecutionArtifact`; investigations (`investigation.py` + `investigation_worker.py`) run a bounded, tool-calling LLM "economic investigator" over a saved comparison and may propose an experiment, which the user explicitly runs/compares via the API. Network calls are deliberately never replayed after a lost lease.

**Entry surfaces sharing the same engine:** `main.py` (FastAPI app, HTTP tracing middleware with W3C `traceparent` propagation, `/health`, `/compare`), `costguard/api.py` (`/api/v1/*` JSON routes), `costguard/web.py` + `templates/` (Jinja server-rendered UI), `costguard/__main__.py` (CLI; `gate` exits 0 pass / 1 fail / 2 inconclusive-or-error), `costguard/mcp_server.py` (read-mostly MCP tools), and `costguard/hook.py` (`ArtifactRecorder`/`CaseRecorder` for apps to record their own artifacts).

**LLM + observability.** `llm.py`'s `LLMClient` picks a provider from env vars (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, `GROQ_API_KEY`, `OLLAMA_BASE_URL`, `GATEWAY_URL`) and falls back to `IntelligentOfflineSimulator` when none are set — this is what keeps tests and demos offline. `observability.py` is a self-contained tracer (`tracer`, spans of kind workflow/retrieval/llm/evaluation) stored in memory, with metrics (P50/P90/P95, TTFT, tokens/s) and OTel JSON export; optional OTLP export via `OTEL_EXPORTER_OTLP_ENDPOINT`.

**Env flags:** `DATABASE_URL`, `GATEWAY_URL`, `BIFROST_VIRTUAL_KEY` (sent as `x-bf-vk`), `BIFROST_PUBLIC_URL`, `COSTGUARD_DEMO=1` (enables demo-seeding endpoints/UI and the `demo/mock_provider.py` profile).

## Other pieces

- `demo_rag.py`, `demo_eval.py`, `simulate_pr_bot.py`: standalone demo scripts.
- `examples/`: sample comparison request and experiment specs (`validate.sh` asserts `examples/comparison.json` yields policy `fail`).
- CI: `.github/workflows/ci.yaml` (Compose build → unit tests → e2e → validate.sh); `costguard_ai_devops.yml` runs tests + a gate on `examples/comparison.json` and posts a PR comment; `deploy-k8s.yaml` deploys `k8s/`. OpenShift manifests and `deploy.sh` are in `openshift/`.
- `docs/` contains academic write-ups (research paper, reports, slides), not developer docs.
