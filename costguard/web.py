"""Small local interface for the complete experiment-to-report flow.

Every page shows saved evidence or an empty state; nothing is invented when the database is empty
or unreachable (a banner says so). The demo (COSTGUARD_DEMO=1) creates real runs on the labelled offline simulator.
"""

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from urllib.parse import parse_qs

from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import auth, catalog, db, providers, trace_store
from .llm import LLMClient
from .observability import tracer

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
templates.env.filters["ts"] = lambda value: (datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                                             if isinstance(value, (int, float)) else "")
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


# Starting points offered on the Run page (saved suites are listed after these).
RUN_TEMPLATES = (
    ("support_suite/baseline.json", "Support bot: 16 customer questions with expected facts"),
    ("experiment_baseline.json", "Quick check: 3 one-word questions (runs offline on the simulator)"),
)


def _run_templates() -> list[dict]:
    items = []
    for name, label in RUN_TEMPLATES:
        try:
            items.append({"id": f"example:{name}", "label": label,
                          "spec": json.loads((root / "examples" / name).read_text())})
        except (OSError, ValueError):
            continue
    return items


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


def _work(artifacts: list, reports: list, investigations: list, active: dict) -> list:
    """Per suite: the runs, the latest comparison and investigation, and the next step, newest first."""
    suites: dict = {}
    for job in active.get("jobs", []):
        suites.setdefault(job.get("suite_id") or "?", {"runs": [], "jobs": []})["jobs"].append(job)
    for run in artifacts:
        suites.setdefault(run["suite_id"], {"runs": [], "jobs": []})["runs"].append(run)
    items = []
    for suite, item in suites.items():
        report = next((r for r in reports if r.get("suite_id") == suite), None)
        found = next((i for i in investigations if report and i["report_id"] == report["id"]), None)
        runs = item["runs"]
        if item["jobs"]:
            job = item["jobs"][0]
            step = ("running", f"Running {job.get('name') or 'a run'} on {job.get('provider')}/{job.get('model')}: "
                               f"{job['progress']} of {job['total']} questions answered", f"/jobs/{job['id']}", "Watch it")
        elif report is None and len(runs) < 2:
            step = ("todo", "Only one run so far. Run the change you are considering (another model or prompt) "
                            "on the same questions.", f"/experiments?suite={suite}", "Run the candidate")
        elif report is None:
            step = ("todo", f"Compare {runs[1]['name']} (baseline) with {runs[0]['name']} (candidate).", "/reports", "Compare")
        elif found and found["state"] in ("queued", "running"):
            step = ("running", "The analyst is investigating this comparison.", f"/investigations/{found['id']}", "Watch it")
        elif report["status"] == "pass":
            step = ("done", "The candidate stays within your limits: it is safe to switch on cost and quality.",
                    f"/reports/{report['id']}", "See the comparison")
        elif found and found["state"] == "completed":
            step = ("todo", "The analyst has findings and may suggest a prompt to try.",
                    f"/investigations/{found['id']}", "Read the findings")
        else:
            step = ("todo", "Ask the analyst why, and get a fix to try." if report["status"] == "fail" else
                    "The evidence is incomplete (see why). Fix the run settings and run again, or ask the analyst.",
                    f"/investigations?report_id={report['id']}", "Find out why")
        latest = max([r["created_at"] for r in runs] + [j.get("created_at") or "" for j in item["jobs"]] + [""])
        items.append({"suite": suite, "runs": runs[:3], "questions": runs[0]["cases"] if runs else None,
                      "report": report, "investigation": found, "step": step, "latest": latest})
    return sorted(items, key=lambda item: item["latest"], reverse=True)[:4]


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    summary = _safe(lambda: db.get_dashboard_summary(limit=8), {})
    work = _safe(lambda: _work(db.list_artifacts(limit=50), db.list_comparisons(limit=50),
                               db.list_investigations(limit=50), db.list_active()), [])
    connected = [name for name in providers.configured() if name != "simulator"]
    return templates.TemplateResponse(request, "dashboard.html", {
        "connected": [catalog.PROVIDER_LABELS.get(name, name) for name in connected],
        "analyst": _safe(db.get_analyst_settings, None),
        "jobs": summary.get("jobs", []), "reports": summary.get("reports", []),
        "artifacts": summary.get("artifacts", []), "investigations": summary.get("investigations", []),
        "demo_enabled": os.environ.get("COSTGUARD_DEMO") == "1", "work": work,
    })


@router.get("/connections", response_class=HTMLResponse)
def connections(request: Request):
    configured = providers.configured()
    analyst = _safe(db.get_analyst_settings, None)
    return templates.TemplateResponse(request, "connections.html", {
        "providers": [{"name": name, "label": catalog.PROVIDER_LABELS.get(name, name), "configured": name in configured,
                       "setting": PROVIDER_SETTINGS[name]}
                      for name in sorted(providers.NAMES, key=lambda name: (name not in configured, name == "simulator"))],
        "model_groups": catalog.groups("analyst"),
        "analyst": analyst,
        "analyst_id": f"{analyst['provider']}/{analyst['model']}" if analyst else None,
    })


def _trace_view() -> dict:
    view = trace_store.collected(limit=25)
    return {"traces": view["traces"], "metrics": {**view["metrics"], "otlp_export": dict(tracer.export_stats)},
            "trace_source": view["source"]}


@router.get("/observability", response_class=HTMLResponse)
def observability_page(request: Request):
    return templates.TemplateResponse(request, "observability.html", {
        **_trace_view(),
        "providers": LLMClient.configured_providers(), "model_groups": catalog.groups(),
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
def experiments(request: Request, suite: str | None = None):
    run_templates = _run_templates()
    # Start from the suite this deployment can run: the support bot on Vertex (GKE), else the
    # offline quick check. ?suite= picks a saved suite instead.
    default = run_templates[0]["id"] if "vertex" in providers.configured() else run_templates[-1]["id"]
    return templates.TemplateResponse(request, "experiments.html", {
        "run_templates": run_templates, "default_template": f"suite:{suite}" if suite else default,
        "model_groups": catalog.groups(),
        "jobs": _safe(lambda: db.list_jobs(limit=25), []), "suites": _safe(db.list_suites, []),
    })


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: str):
    job = _safe(lambda: db.get_job(job_id, live=True), None)
    if job is None:
        raise HTTPException(404, "job not found")
    spec = _safe(lambda: db.get_job_spec(job_id), None) or {}
    price = next((entry for entry in (spec.get("pricing") or {}).get("entries", [])
                  if entry.get("provider") == spec.get("provider") and entry.get("model") == spec.get("model")), None)
    return templates.TemplateResponse(request, "job.html", {"job": job, "spec": spec, "price": price})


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
    sides = {}
    for side in ("baseline", "candidate"):
        artifact = _safe(lambda side=side: db.get_artifact(report["request"][f"{side}_id"]), None)
        config = artifact.configuration if artifact else {}
        sides[side] = {"id": report["request"][f"{side}_id"], "name": artifact.name if artifact else None,
                       "model": f"{config['provider']}/{config['model']}" if config.get("model") else None}
    return templates.TemplateResponse(request, "report.html", {"saved": report, "sides": sides})


@router.get("/artifacts/{artifact_id}", response_class=HTMLResponse)
def artifact_page(request: Request, artifact_id: str):
    art = _safe(lambda: db.get_artifact(artifact_id), None)
    if art is None:
        raise HTTPException(404, "artifact not found")
    return templates.TemplateResponse(request, "artifact.html", {"artifact": art})


@router.get("/scenarios", response_class=HTMLResponse)
def scenarios(request: Request, artifact: str | None = None):
    return templates.TemplateResponse(request, "scenarios.html", {
        "artifacts": _safe(lambda: db.list_artifacts(limit=30), []), "selected": artifact,
        "price_options": [model for model in catalog.flat() if model["price"]],
    })
