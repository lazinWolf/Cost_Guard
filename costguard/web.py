"""Small local interface for the complete experiment-to-report flow.

Every page shows saved evidence or an empty state; nothing is invented when the database is empty
or unreachable (a banner says so). The demo (COSTGUARD_DEMO=1) creates real runs on the labelled offline simulator.
"""

import json
import os
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from urllib.parse import parse_qs

from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import auth, db, providers
from .llm import LLMClient
from .observability import tracer
from .simulator import SCRIPTED_ANALYST

# How each provider is enabled (shown on Connections; values are never displayed).
PROVIDER_SETTINGS = {
    "simulator": "always available, offline, no model is called",
    "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY or GOOGLE_API_KEY", "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY (also Anthropic models: openrouter/anthropic/...)",
    "vertex": "VERTEX_PROJECT, with Workload Identity or gcloud credentials (no key)",
    "ollama": "OLLAMA_BASE_URL", "gateway": "GATEWAY_URL (+ GATEWAY_API_KEY): any OpenAI-compatible endpoint",
}

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["money"] = lambda value: format(Decimal(str(value)), ".8f") if value is not None else "Unknown"
templates.env.filters["pct"] = lambda value: f"{value}%" if value is not None else "n/a"
templates.env.globals["db_online"] = lambda: db.is_db_online()
templates.env.globals["auth_enabled"] = auth.enabled
root = Path(__file__).resolve().parent.parent


def _safe(load, default):
    """Read from the database; an unreachable database yields the empty default (the banner explains)."""
    if not db.is_db_online():
        return default
    try:
        return load()
    except Exception:
        return default


def _example_spec() -> str:
    # Prefill forms with a suite this deployment can run: the support-bot suite on Vertex when
    # configured (GKE), otherwise the offline-simulator example, which runs anywhere.
    name = ("support_suite/baseline.json" if "vertex" in LLMClient.configured_providers()
            else "experiment_baseline.json")
    return (root / "examples" / name).read_text()


def _example_pricing() -> str:
    return json.dumps(json.loads(_example_spec())["pricing"], indent=2)


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    if not auth.enabled():
        return RedirectResponse("/", 303)
    return templates.TemplateResponse(request, "login.html", {"next": auth.safe_next(next), "error": None})


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request):
    if not auth.enabled():
        return RedirectResponse("/", 303)
    form = {key: values[0] for key, values in parse_qs((await request.body()).decode(errors="replace")).items()}
    target = auth.safe_next(form.get("next"))
    address = auth.client_address(request)
    if auth.throttled(address):
        return templates.TemplateResponse(request, "login.html", {
            "next": target, "error": "Too many failed sign-ins. Try again in a few minutes."}, status_code=429)
    user = form.get("username", "")
    if not auth.check_password(user, form.get("password", "")):
        auth.record_failure(address)
        return templates.TemplateResponse(request, "login.html", {
            "next": target, "error": "Wrong username or password."}, status_code=401)
    response = RedirectResponse(target, 303)
    response.set_cookie(auth.SESSION_COOKIE, auth.session_cookie(user), max_age=auth.SESSION_SECONDS,
                        httponly=True, samesite="lax", secure=auth.is_https(request))
    return response


@router.post("/logout")
def logout():
    response = RedirectResponse("/login" if auth.enabled() else "/", 303)
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    summary = _safe(lambda: db.get_dashboard_summary(limit=8), {})
    return templates.TemplateResponse(request, "dashboard.html", {
        "jobs": summary.get("jobs", []), "reports": summary.get("reports", []),
        "artifacts": summary.get("artifacts", []), "investigations": summary.get("investigations", []),
        "demo_enabled": os.environ.get("COSTGUARD_DEMO") == "1",
    })


@router.get("/connections", response_class=HTMLResponse)
def connections(request: Request):
    configured = providers.configured()
    # Suggested analyst models: Vertex models priced in examples/pricing_vertex.json, each other
    # configured provider's default model, and the scripted analyst (simulator).
    vertex_pricing = json.loads((root / "examples" / "pricing_vertex.json").read_text())
    suggestions = [f"vertex/{entry['model']}" for entry in vertex_pricing["entries"]
                   ] if "vertex" in configured else []
    # Known list prices fill the analyst form when one of these models is chosen.
    known_prices = {f"vertex/{entry['model']}": {"version": vertex_pricing["version"],
                                                 "input": entry["input_per_million_usd"],
                                                 "output": entry["output_per_million_usd"]}
                    for entry in vertex_pricing["entries"]}
    known_prices[f"simulator/{SCRIPTED_ANALYST}"] = {"version": "simulator-demo", "input": 0, "output": 0}
    suggestions += [f"{name}/{providers.DEFAULT_MODELS[name]}" for name in configured
                    if name not in {"vertex", "simulator"}]
    suggestions.append(f"simulator/{SCRIPTED_ANALYST}")
    return templates.TemplateResponse(request, "connections.html", {
        "providers": [{"name": name, "configured": name in configured, "setting": PROVIDER_SETTINGS[name]}
                      for name in providers.NAMES],
        "suggestions": suggestions, "known_prices": known_prices,
        "analyst": _safe(db.get_analyst_settings, None),
    })


@router.get("/observability", response_class=HTMLResponse)
def observability_page(request: Request):
    return templates.TemplateResponse(request, "observability.html", {
        "traces": tracer.list_traces(limit=25), "metrics": tracer.get_metrics(),
        "providers": LLMClient.configured_providers(),
        "otel_export": bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")),
    })


@router.get("/investigations", response_class=HTMLResponse)
def investigations_page(request: Request, report_id: str | None = None):
    reports = _safe(lambda: db.list_comparisons(limit=30), [])
    return templates.TemplateResponse(request, "investigations.html", {
        "reports": reports, "selected_report": report_id or (reports[0]["id"] if reports else None),
        "analyst": _safe(db.get_analyst_settings, None),
        "investigations": _safe(lambda: db.list_investigations(limit=30), []),
    })


@router.get("/investigations/{investigation_id}", response_class=HTMLResponse)
def investigation_page(request: Request, investigation_id: str):
    row = _safe(lambda: db.get_investigation(investigation_id), None)
    if row is None:
        raise HTTPException(404, "investigation not found")
    proposal_job = None
    if row.get("proposal_job_id"):
        proposal_job = _safe(lambda: db.get_job(row["proposal_job_id"]), None)
    return templates.TemplateResponse(request, "investigation.html", {
        "investigation": row, "proposal_job": proposal_job,
    })


@router.get("/experiments", response_class=HTMLResponse)
def experiments(request: Request):
    return templates.TemplateResponse(request, "experiments.html", {
        "example": _example_spec(),
        "jobs": _safe(lambda: db.list_jobs(limit=25), []), "suites": _safe(db.list_suites, []),
    })


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: str):
    job = _safe(lambda: db.get_job(job_id), None)
    if job is None:
        raise HTTPException(404, "job not found")
    return templates.TemplateResponse(request, "job.html", {"job": job})


@router.get("/reports", response_class=HTMLResponse)
def reports(request: Request):
    return templates.TemplateResponse(request, "reports.html", {
        "artifacts": _safe(lambda: db.list_artifacts(limit=30), []),
        "reports": _safe(lambda: db.list_comparisons(limit=30), []),
        "pricing": _example_pricing(),
        "policy": _example_policy(),
    })


def _example_policy() -> dict:
    """The policy the CLI examples and the PR gate use, so the UI gates the same way by default."""
    try:
        return json.loads((root / "examples" / "policy.json").read_text())
    except (OSError, ValueError):
        return {}


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def report_page(request: Request, report_id: str):
    report = _safe(lambda: db.get_comparison(report_id), None)
    if report is None:
        raise HTTPException(404, "report not found")
    return templates.TemplateResponse(request, "report.html", {"saved": report})


@router.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
def artifact_page(request: Request, artifact_id: str):
    art = _safe(lambda: db.get_artifact(artifact_id), None)
    if art is None:
        raise HTTPException(404, "artifact not found")
    return templates.TemplateResponse(request, "artifact.html", {"artifact": art})


@router.get("/scenarios", response_class=HTMLResponse)
def scenarios(request: Request):
    return templates.TemplateResponse(request, "scenarios.html", {
        "artifacts": _safe(lambda: db.list_artifacts(limit=30), []), "pricing": _example_pricing(),
    })
