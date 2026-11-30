"""Traces from every CostGuard process, for the Traces page.

Each process (API replicas, the runner) keeps only its own traces in memory and exports them to the
OpenTelemetry Collector, which stores them in Jaeger. When JAEGER_QUERY_URL is set (Compose and
Kubernetes set it), the page reads the shared history from Jaeger's query API, so model calls made by
the runner appear next to the API's requests; this process's own traces are merged in, so nothing
is missing while the exporter's batch is in flight. Without Jaeger only local traces are shown.
"""

import os
from typing import Any, Dict, List, Optional

import httpx

from .observability import Span, Trace, _hex_id, metrics_for, tracer

SERVICE = os.environ.get("OTEL_SERVICE_NAME", "costguard")
_SKIP_TAGS = {"span.kind", "otel.status_code", "otel.status_description", "otel.scope.name",
              "otel.scope.version", "internal.span.format", "costguard.span_kind", "error"}


def query_url() -> Optional[str]:
    url = os.environ.get("JAEGER_QUERY_URL", "").strip().rstrip("/")
    return url or None


def _tag_value(tag: Dict[str, Any]) -> Any:
    value: Any = tag.get("value")
    if tag.get("type") == "int64":
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    if tag.get("type") == "float64":
        try:
            return float(value)
        except (TypeError, ValueError):
            return value
    return value


def from_jaeger(item: Dict[str, Any]) -> Optional[Trace]:
    """Rebuild a Trace from one entry of Jaeger's /api/traces response."""
    spans_in = item.get("spans") or []
    if not spans_in:
        return None
    processes = item.get("processes") or {}
    spans: List[Span] = []
    for raw in spans_in:
        tags = {tag.get("key"): _tag_value(tag) for tag in raw.get("tags") or []}
        start = raw.get("startTime", 0) / 1e6
        duration_ms = raw.get("duration", 0) / 1000.0
        parent = next((ref.get("spanID") for ref in raw.get("references") or []
                       if ref.get("refType") == "CHILD_OF"), None)
        error = str(tags.get("otel.status_code", "")).upper() == "ERROR" or tags.get("error") is True
        process = processes.get(raw.get("processID"), {})
        process_tags = {t.get("key"): t.get("value") for t in process.get("tags") or []}
        host = process_tags.get("costguard.process") or process_tags.get("host.name")
        attributes = {k: v for k, v in tags.items() if k not in _SKIP_TAGS}
        if host:
            attributes.setdefault("process", host)
        spans.append(Span(span_id=raw.get("spanID", ""), trace_id=raw.get("traceID", ""),
                          name=raw.get("operationName", ""), kind=str(tags.get("costguard.span_kind", "internal")),
                          parent_span_id=parent, start_time=start, end_time=start + duration_ms / 1000.0,
                          latency_ms=round(duration_ms, 2), status="error" if error else "ok",
                          attributes=attributes))
    ids = {span.span_id for span in spans}
    roots = [span for span in spans if not span.parent_span_id or span.parent_span_id not in ids]
    root = min(roots or spans, key=lambda span: span.start_time)
    start = min(span.start_time for span in spans)
    end = max(span.end_time or span.start_time for span in spans)
    spans.sort(key=lambda span: span.start_time)
    trace = Trace(trace_id=item.get("traceID", root.trace_id), name=root.name, start_time=start, end_time=end,
                  latency_ms=round((end - start) * 1000.0, 2), root_span_id=root.span_id, spans=spans,
                  status="error" if any(span.status == "error" for span in spans) else "ok",
                  metadata={"source": "jaeger", **({"process": root.attributes["process"]}
                                                   if "process" in root.attributes else {})})
    return trace


def _get(path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    url = query_url()
    if url is None:
        return None
    try:
        response = httpx.get(f"{url}{path}", params=params, timeout=2.5)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def collected(limit: int = 25) -> Dict[str, Any]:
    """Recent traces from all processes (Jaeger) plus this process, newest first, with metrics."""
    local = tracer.snapshot()
    remote: List[Trace] = []
    source = "local"
    if query_url():
        data = _get("/api/traces", {"service": SERVICE, "limit": max(limit * 2, 50), "lookback": "24h"})
        if data is None:
            source = "local-jaeger-unreachable"
        else:
            source = "jaeger"
            remote = [trace for trace in (from_jaeger(item) for item in data.get("data") or []) if trace]
    merged: Dict[str, Trace] = {_hex_id(trace.trace_id, 32): trace for trace in remote}
    for trace in local:  # the local copy has events and metadata Jaeger does not keep
        merged[_hex_id(trace.trace_id, 32)] = trace
    traces = sorted(merged.values(), key=lambda trace: trace.start_time, reverse=True)
    return {"traces": [trace.to_dict() for trace in traces[:limit]], "metrics": metrics_for(traces),
            "source": source, "considered": len(traces)}


def find(trace_id: str) -> Optional[Dict[str, Any]]:
    local = tracer.get_trace(trace_id)
    if local is not None:
        return local
    data = _get(f"/api/traces/{trace_id}")
    items = (data or {}).get("data") or []
    trace = from_jaeger(items[0]) if items else None
    return trace.to_dict() if trace else None
