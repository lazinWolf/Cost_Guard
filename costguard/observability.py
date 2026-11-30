"""
CostGuard Observability: Enterprise Tracing, Span Trees, and Telemetry Engine.
Follows OpenTelemetry standards for LLM workflows, RAG pipelines, and agent loops.
"""

from __future__ import annotations

import contextvars
import hashlib
import math
import os
import queue
import threading
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, TypeGuard
from uuid import uuid4

# Context variables for automatic span hierarchy propagation
_CURRENT_TRACE: contextvars.ContextVar[Optional[Trace]] = contextvars.ContextVar("_CURRENT_TRACE", default=None)
_CURRENT_SPAN: contextvars.ContextVar[Optional[Span]] = contextvars.ContextVar("_CURRENT_SPAN", default=None)
# Parent span id received from an upstream service (W3C traceparent), used for the root span.
_REMOTE_PARENT: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("_REMOTE_PARENT", default=None)



# One background exporter batches finished traces to OTLP/HTTP.
EXPORT_QUEUE_SIZE = 2048
EXPORT_BATCH_SIZE = 64
EXPORT_BATCH_SECONDS = 1.0

@dataclass
class SpanEvent:
    name: str
    timestamp: float
    attributes: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Span:
    span_id: str
    trace_id: str
    name: str
    kind: str  # "workflow" | "retrieval" | "llm" | "tool" | "evaluation" | "internal"
    parent_span_id: Optional[str] = None
    start_time: float = field(default_factory=time.time)
    end_time: Optional[float] = None
    latency_ms: float = 0.0
    status: str = "ok"  # "ok" | "error"
    attributes: Dict[str, Any] = field(default_factory=dict)
    events: List[SpanEvent] = field(default_factory=list)

    def finish(self, status: str = "ok", error: Optional[str] = None):
        self.end_time = time.time()
        self.latency_ms = round((self.end_time - self.start_time) * 1000.0, 2)
        self.status = status
        if error:
            self.attributes["error.message"] = str(error)
            self.status = "error"

    def add_event(self, name: str, attributes: Optional[Dict[str, Any]] = None):
        self.events.append(SpanEvent(name=name, timestamp=time.time(), attributes=attributes or {}))

    def set_attribute(self, key: str, value: Any):
        self.attributes[key] = value

    def offset_ms(self, trace_start: Optional[float]) -> Optional[float]:
        """Milliseconds from the trace start to this span's start (never negative), or None if unknown."""
        if trace_start is None:
            return None
        return round(max(self.start_time - trace_start, 0.0) * 1000.0, 2)

    def to_dict(self, trace_start: Optional[float] = None) -> Dict[str, Any]:
        return {
            "span_id": self.span_id,
            "trace_id": self.trace_id,
            "parent_span_id": self.parent_span_id,
            "name": self.name,
            "kind": self.kind,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "offset_ms": self.offset_ms(trace_start),
            "latency_ms": self.latency_ms,
            "status": self.status,
            "attributes": self.attributes,
            "events": [asdict(e) for e in self.events],
        }


@dataclass
class Trace:
    trace_id: str
    name: str
    start_time: float = field(default_factory=time.time)
    end_time: Optional[float] = None
    latency_ms: float = 0.0
    status: str = "ok"
    root_span_id: Optional[str] = None
    spans: List[Span] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def finish(self, status: str = "ok"):
        self.end_time = time.time()
        self.latency_ms = round((self.end_time - self.start_time) * 1000.0, 2)
        if any(s.status == "error" for s in self.spans):
            self.status = "error"
        else:
            self.status = status

    def to_dict(self) -> Dict[str, Any]:
        total_prompt_tokens = sum(s.attributes.get("prompt_tokens") or 0 for s in self.spans)
        total_completion_tokens = sum(s.attributes.get("completion_tokens") or 0 for s in self.spans)
        total_cost_usd = sum(float(s.attributes.get("cost_usd") or 0.0) for s in self.spans)

        return {
            "trace_id": self.trace_id,
            "name": self.name,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "latency_ms": self.latency_ms,
            "status": self.status,
            "root_span_id": self.root_span_id,
            "span_count": len(self.spans),
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
            "total_tokens": total_prompt_tokens + total_completion_tokens,
            "total_cost_usd": round(total_cost_usd, 6),
            "spans": [s.to_dict(self.start_time) for s in self.spans],
            "metadata": self.metadata,
        }


_HEX = set("0123456789abcdef")


def _valid_hex_id(value: Optional[str], length: int) -> TypeGuard[str]:
    return value is not None and len(value) == length and set(value) <= _HEX and set(value) != {"0"}


def _hex_id(value: str, length: int) -> str:
    """Return `value` if it is a valid W3C/OTel id, else a stable hex digest of it."""
    if _valid_hex_id(value, length):
        return value
    return hashlib.sha256(value.encode()).hexdigest()[:length]


class TraceContext:
    def __init__(self, tracer: ObservabilityTracer, name: str, metadata: Optional[Dict[str, Any]] = None,
                 trace_id: Optional[str] = None, remote_parent_span_id: Optional[str] = None):
        self.tracer = tracer
        self.trace = Trace(
            trace_id=trace_id if _valid_hex_id(trace_id, 32) else uuid4().hex,
            name=name,
            metadata=metadata or {},
        )
        self.remote_parent_span_id = (
            remote_parent_span_id if _valid_hex_id(remote_parent_span_id, 16) else None
        )
        self.token: Optional[contextvars.Token] = None

    def __enter__(self) -> Trace:
        self.token = _CURRENT_TRACE.set(self.trace)
        self._remote_parent_token = _REMOTE_PARENT.set(self.remote_parent_span_id)
        return self.trace

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self.trace.finish(status="error")
        else:
            self.trace.finish(status="ok")
        self.tracer._record_trace(self.trace)
        _CURRENT_TRACE.reset(self.token)
        _REMOTE_PARENT.reset(self._remote_parent_token)


class SpanContext:
    def __init__(
        self,
        tracer: ObservabilityTracer,
        name: str,
        kind: str = "workflow",
        attributes: Optional[Dict[str, Any]] = None,
    ):
        self.tracer = tracer
        self.name = name
        self.kind = kind
        self.attributes = attributes or {}
        self.span: Optional[Span] = None
        self.token: Optional[contextvars.Token] = None
        self._temp_trace_ctx: Optional[TraceContext] = None

    def __enter__(self) -> Span:
        current_trace = _CURRENT_TRACE.get()
        if current_trace is None:
            # Auto-wrap in an ephemeral trace
            self._temp_trace_ctx = self.tracer.start_trace(f"trace_{self.name}")
            current_trace = self._temp_trace_ctx.__enter__()
        else:
            self._temp_trace_ctx = None

        parent_span = _CURRENT_SPAN.get()
        parent_id = parent_span.span_id if parent_span else _REMOTE_PARENT.get()

        self.span = Span(
            span_id=uuid4().hex[:16],
            trace_id=current_trace.trace_id,
            name=self.name,
            kind=self.kind,
            parent_span_id=parent_id,
            attributes=dict(self.attributes),
        )

        if not current_trace.root_span_id:
            current_trace.root_span_id = self.span.span_id

        current_trace.spans.append(self.span)
        self.token = _CURRENT_SPAN.set(self.span)
        return self.span

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.span:
            if exc_type is not None:
                self.span.finish(status="error", error=str(exc_val))
            else:
                # Keep an error status set explicitly inside the span.
                self.span.finish(status=self.span.status)
        if self.token:
            _CURRENT_SPAN.reset(self.token)
        if self._temp_trace_ctx:
            self._temp_trace_ctx.__exit__(exc_type, exc_val, exc_tb)


_OTEL_SPAN_KIND = {"internal": 1, "workflow": 1, "retrieval": 1, "evaluation": 1, "tool": 1,
                   "server": 2, "llm": 3}


def _percentile(sorted_values: List[float], q: float) -> Optional[float]:
    """Nearest-rank percentile (the same rule as the economic engine's p95)."""
    if not sorted_values:
        return None
    return sorted_values[max(math.ceil(q * len(sorted_values)) - 1, 0)]


def _otel_attribute(key: str, value: Any) -> Dict[str, Any]:
    typed: Dict[str, Any]
    if isinstance(value, bool):
        typed = {"boolValue": value}
    elif isinstance(value, int):
        typed = {"intValue": str(value)}
    elif isinstance(value, (float, Decimal)):
        typed = {"doubleValue": float(value)}
    else:
        typed = {"stringValue": str(value)}
    return {"key": key, "value": typed}


class ObservabilityTracer:
    """Central Telemetry and Tracing Collector."""

    def __init__(self, max_traces: int = 500, seed_demo: Optional[bool] = None):
        self._traces: List[Trace] = []
        self._lock = threading.Lock()
        self._export_queue: "queue.Queue[Trace]" = queue.Queue(maxsize=EXPORT_QUEUE_SIZE)
        self._export_lock = threading.Lock()
        self._export_thread: Optional[threading.Thread] = None
        self.export_stats = {"exported": 0, "failed": 0, "dropped": 0}
        self.max_traces = max_traces
        self._cached_metrics: Optional[Dict[str, Any]] = None
        if seed_demo is None:
            seed_demo = os.environ.get("COSTGUARD_DEMO") == "1"
        if seed_demo:
            self._seed_demo_traces()

    def start_trace(self, name: str, metadata: Optional[Dict[str, Any]] = None, *,
                    trace_id: Optional[str] = None,
                    remote_parent_span_id: Optional[str] = None) -> TraceContext:
        return TraceContext(self, name, metadata, trace_id, remote_parent_span_id)

    def start_span(
        self,
        name: str,
        kind: str = "workflow",
        attributes: Optional[Dict[str, Any]] = None,
    ) -> SpanContext:
        return SpanContext(self, name, kind, attributes)

    def _record_trace(self, trace: Trace):
        with self._lock:
            self._traces.append(trace)
            if len(self._traces) > self.max_traces:
                self._traces.pop(0)
            self._cached_metrics = None
        if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            self._enqueue_export(trace)

    def _enqueue_export(self, trace: Trace):
        """Hand a finished trace to one background exporter; drop (and count) when the queue is full."""
        with self._export_lock:
            if self._export_thread is None or not self._export_thread.is_alive():
                self._export_thread = threading.Thread(target=self._export_loop, name="otlp-exporter", daemon=True)
                self._export_thread.start()
        try:
            self._export_queue.put_nowait(trace)
        except queue.Full:
            self.export_stats["dropped"] += 1

    def _export_loop(self):
        while True:
            batch = [self._export_queue.get()]
            deadline = time.monotonic() + EXPORT_BATCH_SECONDS
            while len(batch) < EXPORT_BATCH_SIZE:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    batch.append(self._export_queue.get(timeout=remaining))
                except queue.Empty:
                    break
            key = "exported" if self.export_to_otlp(traces=batch) else "failed"
            self.export_stats[key] += len(batch)

    def list_traces(self, limit: int = 50, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            filtered = self._traces
            if status:
                filtered = [t for t in filtered if t.status == status]
            return [t.to_dict() for t in reversed(filtered[-limit:])]

    def get_trace(self, trace_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            for t in self._traces:
                if t.trace_id == trace_id:
                    return t.to_dict()
        return None

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            if self._cached_metrics is not None:
                return {**self._cached_metrics, "otlp_export": dict(self.export_stats)}

            traces = self._traces
            all_spans = [s for t in traces for s in t.spans]
            latencies = sorted(t.latency_ms for t in traces)
            llm_spans = [s for s in all_spans if s.kind == "llm"]

            def numeric(name: str, spans=all_spans) -> List[float]:
                return [
                    s.attributes[name] for s in spans
                    if isinstance(s.attributes.get(name), (int, float))
                    and not isinstance(s.attributes.get(name), bool)
                ]

            # Simulated calls take microseconds, so they would swamp TTFT and throughput: those
            # KPIs describe real model calls only. Token totals include everything.
            real_llm = [s for s in llm_spans if not s.attributes.get("simulated")]
            ttft_values = numeric("ttft_ms", real_llm)
            prompt_toks = int(sum(numeric("prompt_tokens")))
            comp_toks = int(sum(numeric("completion_tokens")))
            real_comp_toks = int(sum(numeric("completion_tokens", real_llm)))
            # Generation time excludes time to first token (queueing, model load, prompt processing)
            # when it is known; otherwise the whole call counts.
            def generation_ms(span) -> float:
                ttft = span.attributes.get("ttft_ms")
                if isinstance(ttft, (int, float)) and 0 <= ttft < span.latency_ms:
                    return span.latency_ms - ttft
                return span.latency_ms
            gen_seconds = sum(generation_ms(s) / 1000.0 for s in real_llm if s.latency_ms > 0)
            spans_by_kind: Dict[str, int] = {}
            for s in all_spans:
                spans_by_kind[s.kind] = spans_by_kind.get(s.kind, 0) + 1

            # Unknown values are None rather than invented defaults.
            res = {
                "total_traces": len(traces),
                "total_spans": len(all_spans),
                "synthetic_traces": sum(1 for t in traces if t.metadata.get("synthetic")),
                "simulated_llm_calls": sum(1 for s in llm_spans if s.attributes.get("simulated")),
                "mean_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
                "p50_latency_ms": _percentile(latencies, 0.50),
                "p95_latency_ms": _percentile(latencies, 0.95),
                "avg_ttft_ms": round(sum(ttft_values) / len(ttft_values), 2) if ttft_values else None,
                "total_prompt_tokens": prompt_toks,
                "total_completion_tokens": comp_toks,
                "total_tokens": prompt_toks + comp_toks,
                "tokens_per_second": round(real_comp_toks / gen_seconds, 1) if gen_seconds > 0 else None,
                "error_rate_percent": (
                    round(sum(1 for t in traces if t.status == "error") / len(traces) * 100.0, 2)
                    if traces else None
                ),
                "spans_by_kind": spans_by_kind,
                "total_cost_usd": round(sum(numeric("cost_usd")), 6),
            }
            self._cached_metrics = res
            return {**res, "otlp_export": dict(self.export_stats)}

    def export_otel(self, traces: Optional[List[Trace]] = None) -> Dict[str, Any]:
        """Export traces as OTLP/JSON (one resource, one instrumentation scope)."""
        with self._lock:
            selected = list(self._traces) if traces is None else list(traces)
        otel_spans = []
        for trace in selected:
            trace_id = _hex_id(trace.trace_id, 32)
            for s in trace.spans:
                span = {
                    "traceId": trace_id,
                    "spanId": _hex_id(s.span_id, 16),
                    "name": s.name,
                    "kind": _OTEL_SPAN_KIND.get(s.kind, 1),
                    "startTimeUnixNano": str(int(s.start_time * 1e9)),
                    "endTimeUnixNano": str(int((s.end_time or s.start_time) * 1e9)),
                    "status": {"code": 1 if s.status == "ok" else 2},
                    "attributes": [_otel_attribute(k, v) for k, v in s.attributes.items()]
                    + [_otel_attribute("costguard.span_kind", s.kind)],
                    "events": [
                        {"name": e.name, "timeUnixNano": str(int(e.timestamp * 1e9)),
                         "attributes": [_otel_attribute(k, v) for k, v in e.attributes.items()]}
                        for e in s.events
                    ],
                }
                if s.parent_span_id:
                    span["parentSpanId"] = _hex_id(s.parent_span_id, 16)
                otel_spans.append(span)
        return {"resourceSpans": [{
            "resource": {"attributes": [
                _otel_attribute("service.name", os.environ.get("OTEL_SERVICE_NAME", "costguard")),
            ]},
            "scopeSpans": [{"scope": {"name": "costguard.observability"}, "spans": otel_spans}],
        }]}

    def export_to_otlp(self, endpoint: Optional[str] = None, traces: Optional[List[Trace]] = None) -> bool:
        """POST traces to an OTLP/HTTP collector (OTEL_EXPORTER_OTLP_ENDPOINT, base URL or full path)."""
        target = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        if not target:
            return False
        if not target.rstrip("/").endswith("/v1/traces"):
            target = target.rstrip("/") + "/v1/traces"
        try:
            import httpx
            with httpx.Client(timeout=3.0) as client:
                res = client.post(target, json=self.export_otel(traces))
                return res.status_code in (200, 202)
        except Exception:
            return False

    def _seed_demo_traces(self):
        """Seed representative traces so UI and telemetry are functional immediately."""
        now = time.time()
        # Seed 1: RAG Code Q&A Trace
        t1 = Trace(trace_id="trc-rag-qa-01", name="rag_pipeline_query", start_time=now - 120)
        s1_root = Span(
            span_id="spn-root-1",
            trace_id=t1.trace_id,
            name="rag_task_execution",
            kind="workflow",
            start_time=now - 120,
            end_time=now - 119.55,
            latency_ms=450.0,
            status="ok",
            attributes={"task": "codebase_qa", "query": "How does CostGuard gate economic regressions?"},
        )
        s1_retrieval = Span(
            span_id="spn-ret-1",
            trace_id=t1.trace_id,
            parent_span_id="spn-root-1",
            name="semantic_retrieval",
            kind="retrieval",
            start_time=now - 120,
            end_time=now - 119.92,
            latency_ms=80.0,
            status="ok",
            attributes={"top_k": 2, "retrieved_chunks": 2, "retrieved_tokens": 224, "sources": "README.md, VISION.md"},
        )
        s1_llm = Span(
            span_id="spn-llm-1",
            trace_id=t1.trace_id,
            parent_span_id="spn-root-1",
            name="llm_inference:gpt-4o-mini",
            kind="llm",
            start_time=now - 119.92,
            end_time=now - 119.57,
            latency_ms=350.0,
            status="ok",
            attributes={
                "provider": "openai-compatible",
                "model": "gpt-4o-mini",
                "prompt_tokens": 600,
                "completion_tokens": 200,
                "ttft_ms": 22.4,
                "tokens_per_sec": 48.2,
                "cost_usd": 0.02100,
            },
        )
        s1_eval = Span(
            span_id="spn-eval-1",
            trace_id=t1.trace_id,
            parent_span_id="spn-root-1",
            name="policy_evaluator",
            kind="evaluation",
            start_time=now - 119.57,
            end_time=now - 119.55,
            latency_ms=20.0,
            status="ok",
            attributes={"quality_score": 0.85, "policy_status": "pass"},
        )
        t1.root_span_id = "spn-root-1"
        t1.spans = [s1_root, s1_retrieval, s1_llm, s1_eval]
        t1.end_time = now - 119.55
        t1.latency_ms = 450.0
        t1.metadata["synthetic"] = True
        self._traces.append(t1)

        # Seed 2: Bloated PR Regression Trace (Candidate k=8)
        t2 = Trace(trace_id="trc-bloated-pr-02", name="pr_ci_regression_eval", start_time=now - 60)
        s2_root = Span(
            span_id="spn-root-2",
            trace_id=t2.trace_id,
            name="ci_cd_pr_gate",
            kind="workflow",
            start_time=now - 60,
            end_time=now - 58.85,
            latency_ms=1150.0,
            status="ok",
            attributes={"pr_number": 42, "experiment": "k=8 context expansion"},
        )
        s2_retrieval = Span(
            span_id="spn-ret-2",
            trace_id=t2.trace_id,
            parent_span_id="spn-root-2",
            name="semantic_retrieval_bloated",
            kind="retrieval",
            start_time=now - 60,
            end_time=now - 59.78,
            latency_ms=220.0,
            status="ok",
            attributes={"top_k": 8, "retrieved_chunks": 8, "retrieved_tokens": 2300, "warning": "context inflation"},
        )
        s2_llm = Span(
            span_id="spn-llm-2",
            trace_id=t2.trace_id,
            parent_span_id="spn-root-2",
            name="llm_inference:gpt-4o-mini",
            kind="llm",
            start_time=now - 59.78,
            end_time=now - 58.87,
            latency_ms=910.0,
            status="ok",
            attributes={
                "provider": "openai-compatible",
                "model": "gpt-4o-mini",
                "prompt_tokens": 2400,
                "completion_tokens": 220,
                "ttft_ms": 38.5,
                "tokens_per_sec": 34.1,
                "cost_usd": 0.04920,
            },
        )
        s2_eval = Span(
            span_id="spn-eval-2",
            trace_id=t2.trace_id,
            parent_span_id="spn-root-2",
            name="policy_gate_check",
            kind="evaluation",
            start_time=now - 58.87,
            end_time=now - 58.85,
            latency_ms=20.0,
            status="error",
            attributes={"policy_status": "fail", "violation": "cost increase 134.29% exceeds 25%"},
        )
        t2.root_span_id = "spn-root-2"
        t2.spans = [s2_root, s2_retrieval, s2_llm, s2_eval]
        t2.end_time = now - 58.85
        t2.latency_ms = 1150.0
        t2.status = "error"
        t2.metadata["synthetic"] = True
        self._traces.append(t2)


# Global singleton tracer
tracer = ObservabilityTracer()


class W3CTraceContext(NamedTuple):
    """A parsed incoming W3C trace context (traceparent plus optional tracestate)."""
    trace_id: str
    parent_span_id: str
    sampled: bool
    tracestate: Optional[str] = None


TRACESTATE_MAX_CHARS = 512
TRACESTATE_MAX_MEMBERS = 32
_TRACEPARENT_V00_LENGTH = 55


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def _parse_traceparent(value: str) -> Optional[tuple[str, str, bool]]:
    """Parse a traceparent value as (trace_id, parent_span_id, sampled), or None when invalid.

    Version 00 is strict: exactly `00-<32 hex>-<16 hex>-<2 hex>` (55 chars), lowercase hex,
    non-zero ids. Version ff is forbidden. Unknown future versions are parsed leniently as the
    spec requires: the first four fields must still be well-formed, but extra data after a
    further '-' is ignored.
    """
    value = value.strip()
    if len(value) < _TRACEPARENT_V00_LENGTH or value[2] != "-":
        return None
    version = value[:2]
    if not set(version) <= _HEX or version == "ff":
        return None
    if version == "00":
        if len(value) != _TRACEPARENT_V00_LENGTH:
            return None
    elif len(value) > _TRACEPARENT_V00_LENGTH and value[_TRACEPARENT_V00_LENGTH] != "-":
        return None
    trace_id, parent_id, flags = value[3:35], value[36:52], value[53:55]
    if value[35] != "-" or value[52] != "-":
        return None
    if not (_valid_hex_id(trace_id, 32) and _valid_hex_id(parent_id, 16) and set(flags) <= _HEX):
        return None
    return trace_id, parent_id, bool(int(flags, 16) & 0x01)


def _valid_tracestate(value: Optional[str]) -> Optional[str]:
    """Return `value` unchanged if it is within the W3C size limits, else None (drop it)."""
    if not value or not value.strip():
        return None
    if len(value) > TRACESTATE_MAX_CHARS:
        return None
    if len([member for member in value.split(",") if member.strip()]) > TRACESTATE_MAX_MEMBERS:
        return None
    return value


def parse_w3c_trace_context(headers: Mapping[str, str]) -> Optional[W3CTraceContext]:
    """Parse the incoming W3C `traceparent` / `tracestate` headers (names are case-insensitive).

    Returns None when there is no valid traceparent; tracestate is ignored in that case. An
    oversized tracestate (over 512 chars or 32 list members) is dropped rather than truncated.
    """
    parsed = _parse_traceparent(_header(headers, "traceparent") or "")
    if parsed is None:
        return None
    trace_id, parent_id, sampled = parsed
    return W3CTraceContext(trace_id, parent_id, sampled, _valid_tracestate(_header(headers, "tracestate")))


def extract_w3c_trace_context(headers: Mapping[str, str]) -> tuple[Optional[str], Optional[str]]:
    """Extract (trace_id, parent_span_id) from the W3C 'traceparent' header; see parse_w3c_trace_context."""
    context = parse_w3c_trace_context(headers)
    return (context.trace_id, context.parent_span_id) if context else (None, None)


def inject_w3c_trace_context(trace_id: str, span_id: str, *, sampled: bool = True,
                             tracestate: Optional[str] = None) -> Dict[str, str]:
    """Generate the W3C 'traceparent' (and, when given, 'tracestate') headers for propagation.

    `sampled` sets the trace-flags sampled bit. The in-process tracer records every trace
    regardless; the flag only tells downstream services what the caller decided (a trace
    started here, with no incoming context, is advertised as sampled). `tracestate` is passed
    through unchanged, or dropped if it exceeds the W3C limits.
    """
    headers = {"traceparent": f"00-{_hex_id(trace_id, 32)}-{_hex_id(span_id, 16)}-{'01' if sampled else '00'}"}
    state = _valid_tracestate(tracestate)
    if state:
        headers["tracestate"] = state
    return headers
