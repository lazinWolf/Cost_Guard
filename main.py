import decimal

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError

from costguard import ComparisonReport, ComparisonRequest, compare_workloads
from costguard import auth
from costguard.api import router
from costguard.observability import extract_w3c_trace_context, inject_w3c_trace_context, tracer
from costguard.web import router as web_router
from costguard.config import load_env
from costguard.db import DatabaseUnavailable

load_env()

app = FastAPI(
    title="CostGuard API",
    description="Economic regression analysis and OpenTelemetry observability for AI workloads",
)


MAX_BODY_BYTES = 10 * 1024 * 1024


@app.middleware("http")
async def limit_body_size(request: Request, call_next):
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
        return JSONResponse({"detail": f"request body exceeds {MAX_BODY_BYTES // (1024 * 1024)} MB"}, 413)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # FastAPI echoes each invalid input back; for large bodies that multiplies the payload.
    errors = [{key: value for key, value in error.items() if key not in ("input", "ctx", "url")}
              for error in exc.errors()[:20]]
    return JSONResponse({"detail": jsonable_encoder(errors)}, 422)


@app.exception_handler(decimal.InvalidOperation)
async def decimal_overflow(request: Request, exc: decimal.InvalidOperation):
    return JSONResponse({"detail": "numbers are too large to calculate exactly"}, 422)


@app.exception_handler(DBAPIError)
@app.exception_handler(DatabaseUnavailable)
async def database_unavailable(request: Request, exc: Exception):
    return JSONResponse({"detail": "database unavailable"}, 503)


# Health checks, telemetry reads and status polling would otherwise evict real traces.
UNTRACED_PREFIXES = ("/health", "/api/v1/ready", "/api/v1/observability", "/observability", "/static", "/favicon")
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
                            remote_parent_span_id=parent_id) as trace:
        with tracer.start_span(f"{request.method} {request.url.path}", kind="server") as span:
            span.set_attribute("http.request.method", request.method)
            span.set_attribute("url.path", request.url.path)
            response = await call_next(request)
            # Name by route template (OTel HTTP convention), not the raw path with its IDs.
            route = getattr(request.scope.get("route"), "path", None)
            if route:
                span.set_attribute("http.route", route)
                span.name = trace.name = f"{request.method} {route}"
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 500:
                span.status = "error"
            for key, value in inject_w3c_trace_context(span.trace_id, span.span_id).items():
                response.headers[key] = value
            return response


# Registered last, so they run first: sign-in is checked before tracing or any route.
app.middleware("http")(auth.require_login)
app.middleware("http")(auth.security_headers)

app.include_router(router)
app.include_router(web_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/compare", response_model=ComparisonReport)
def compare(request: ComparisonRequest) -> ComparisonReport:
    return compare_workloads(request)
