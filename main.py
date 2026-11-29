import time
from fastapi import FastAPI, Request
from fastapi.responses import Response

from costguard import ComparisonReport, ComparisonRequest, compare_workloads
from costguard.api import router
from costguard.observability import extract_w3c_trace_context, inject_w3c_trace_context, tracer
from costguard.web import router as web_router
from costguard.config import load_env

load_env()

app = FastAPI(
    title="CostGuard API",
    description="Economic regression analysis and OpenTelemetry observability for AI workloads",
)


# Health checks, telemetry reads and status polling would otherwise evict real traces.
UNTRACED_PREFIXES = ("/health", "/api/v1/ready", "/api/v1/observability", "/static", "/favicon")
UNTRACED_POLLING = ("/api/v1/jobs/", "/api/v1/investigations/")


def _traced(request: Request) -> bool:
    path = request.url.path
    if path.startswith(UNTRACED_PREFIXES):
        return False
    return not (request.method == "GET" and path.startswith(UNTRACED_POLLING))


@app.middleware("http")
async def otel_tracing_middleware(request: Request, call_next):
    if not _traced(request):
        return await call_next(request)
    # Join the caller's distributed trace when a valid W3C traceparent is forwarded.
    trace_id, parent_id = extract_w3c_trace_context(dict(request.headers))
    with tracer.start_trace(f"{request.method} {request.url.path}", trace_id=trace_id,
                            remote_parent_span_id=parent_id):
        with tracer.start_span(f"{request.method} {request.url.path}", kind="server") as span:
            span.set_attribute("http.request.method", request.method)
            span.set_attribute("url.path", request.url.path)
            response = await call_next(request)
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                span.status = "error"
            for key, value in inject_w3c_trace_context(span.trace_id, span.span_id).items():
                response.headers[key] = value
            return response


app.include_router(router)
app.include_router(web_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/compare", response_model=ComparisonReport)
def compare(request: ComparisonRequest) -> ComparisonReport:
    return compare_workloads(request)
