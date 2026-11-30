"""
CostGuard LLM client: one interface over OpenAI-compatible providers, with honest evidence.

Every response says where its numbers came from:
- token counts are the provider's own `usage` (usage_source="provider"), or missing;
- cost comes from a PricingCatalog, or is None when the model is unpriced;
- TTFT is measured only on streamed calls (time to the first generated token, answer or reasoning);
- reasoning models' hidden reasoning is kept apart from the answer (`reasoning`), and an answer
  cut off by the token limit is flagged (`truncated`), so an empty reply never looks like success;
- the offline simulator is a labelled provider ("simulator"), never presented as a live model.

Free tiers are rate limited: calls are paced per provider (COSTGUARD_MIN_INTERVAL_<PROVIDER>
seconds, with conservative defaults) and HTTP 429/503 are retried with Retry-After. Those retries
are reported on the response (`rate_limit_retries`) but are not workload retries in an artifact.

Passing a `hook.CaseRecorder` records each call into an ExecutionArtifact case, so the same
calls can be compared and gated by the economic engine.
Anthropic models are reached through the gateway (GATEWAY_URL, e.g. Bifrost) or OpenRouter.
Google Vertex AI ("vertex": Gemini and Model Garden) needs no API key: it uses OAuth tokens from
Workload Identity or gcloud (see vertex.py). It is never chosen automatically; ask for it explicitly.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, Final, List, Literal, Optional, Sequence, get_args

import httpx

from .models import ModelCall, PricingCatalog
from .observability import tracer
from .vertex import VertexConfig, VertexError, error_detail, tokens as vertex_tokens, vertex_model_id, vertex_usage

if TYPE_CHECKING:
    from .hook import CaseRecorder

SIMULATOR: Final = "simulator"
PROVIDERS = {
    # name: (base URL, API-key env vars in order of preference)
    "openai": ("https://api.openai.com/v1", ("OPENAI_API_KEY",)),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "groq": ("https://api.groq.com/openai/v1", ("GROQ_API_KEY",)),
    "openrouter": ("https://openrouter.ai/api/v1", ("OPENROUTER_API_KEY",)),
}
ProviderName = Literal["openai", "gemini", "groq", "openrouter", "vertex", "ollama", "gateway", "simulator"]
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-20b",
                  "openrouter": "nvidia/nemotron-3.5-lightning:free", "vertex": "gemini-3.5-flash-lite",
                  "ollama": "llama3", "gateway": "gpt-4o-mini", SIMULATOR: "offline-simulator"}
assert set(get_args(ProviderName)) == set(DEFAULT_MODELS), "ProviderName must list every provider"
# Seconds between calls per provider; free tiers allow roughly 30 (Groq), 10-15 (Gemini) and
# 20 (OpenRouter) requests per minute. Override with COSTGUARD_MIN_INTERVAL_<PROVIDER>.
DEFAULT_MIN_INTERVAL = {"groq": 2.5, "gemini": 6.5, "openrouter": 3.5}
RETRY_STATUSES = {429, 503}
MAX_RATE_LIMIT_RETRIES = 4
MAX_RETRY_WAIT_S = 60.0


class LLMError(RuntimeError):
    """A provider call failed and simulator fallback was not allowed."""


@dataclass
class LLMMessage:
    role: str  # "system" | "user" | "assistant"
    content: str


@dataclass
class LLMResponse:
    content: str
    model: str
    provider: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    total_tokens: Optional[int]
    latency_ms: float
    ttft_ms: Optional[float]
    cost_usd: Optional[float]
    usage_source: str  # "provider" | "missing"
    simulated: bool
    requested_provider: Optional[str] = None
    fallback_reason: Optional[str] = None
    finish_reason: str = "stop"
    reasoning: Optional[str] = None          # hidden reasoning text, if the provider returns it
    reasoning_tokens: Optional[int] = None   # part of completion_tokens, if reported
    truncated: bool = False                  # stopped by max_tokens
    rate_limit_retries: int = 0
    trace_id: Optional[str] = None
    span_id: Optional[str] = None

    @property
    def answered(self) -> bool:
        """True when the model produced answer text (not only reasoning)."""
        return bool(self.content.strip())

    def to_dict(self) -> Dict[str, Any]:
        return {**asdict(self), "answered": self.answered}


@dataclass
class _ProviderResult:
    content: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    ttft_ms: Optional[float]
    finish_reason: str = "stop"
    reasoning: Optional[str] = None
    reasoning_tokens: Optional[int] = None
    retries: int = 0


class _RetryableHTTPError(Exception):
    def __init__(self, status: int, wait: float):
        super().__init__(f"HTTP {status}")
        self.status, self.wait = status, wait


def _sim_tokens(text: str) -> int:
    """The simulator's own tokenizer: about 4 tokens per 3 words. Exact for the simulator."""
    return max(len(text.split()) * 4 // 3, 1)


class OfflineSimulator:
    """Deterministic stand-in model for offline demos and tests. It performs no reasoning."""

    def generate(self, messages: List[LLMMessage]) -> str:
        user = " ".join(m.content for m in messages if m.role == "user")
        context = " ".join(m.content for m in messages if m.role == "system")
        terms = ", ".join(list(dict.fromkeys(re.findall(r"[A-Za-z_]{5,}", user)))[:5])
        sources = sorted(set(re.findall(r"^\[([\w./-]+\.\w+)\]$", context, re.MULTILINE)))
        answer = f"[offline simulator: no model was called] Request terms: {terms or 'none'}."
        if sources:
            answer += f" Context supplied from: {', '.join(sources)}."
        return answer


class _Pacer:
    """Spaces calls to one provider so free-tier request-per-minute limits are respected."""

    def __init__(self):
        self._lock = threading.Lock()
        self._next: Dict[str, float] = {}

    def wait(self, provider: str) -> None:
        interval = float(os.environ.get(f"COSTGUARD_MIN_INTERVAL_{provider.upper()}",
                                        DEFAULT_MIN_INTERVAL.get(provider, 0)))
        if interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(provider, 0.0))
            self._next[provider] = start + interval
        if start > now:
            time.sleep(start - now)


class LLMClient:
    """Unified client. Spans carry provider, usage source, cost and simulation flags."""

    def __init__(self, pricing: Optional[PricingCatalog] = None):
        self.pricing = pricing
        self.simulator = OfflineSimulator()
        self.pacer = _Pacer()

    def chat_completion(
        self,
        messages: Sequence[Dict[str, str] | LLMMessage],
        model: Optional[str] = None,
        provider: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        timeout: float = 60.0,
        *,
        stream: bool = False,
        allow_simulator_fallback: Optional[bool] = None,
        recorder: Optional["CaseRecorder"] = None,
    ) -> LLMResponse:
        norm = [m if isinstance(m, LLMMessage) else LLMMessage(m.get("role", "user"), m.get("content", ""))
                for m in messages]
        requested, model = self._resolve(provider, model)
        if allow_simulator_fallback is None:
            allow_simulator_fallback = os.environ.get("COSTGUARD_SIMULATOR_FALLBACK", "1") != "0"

        with tracer.start_span(f"llm:{requested}:{model}", kind="llm",
                               attributes={"provider": requested, "model": model,
                                           "max_tokens": max_tokens}) as span:
            served, fallback_reason = requested, None
            started = time.monotonic()
            try:
                result = self._execute(norm, requested, model, temperature, max_tokens, timeout, stream)
            except Exception as exc:
                fallback_reason = f"{type(exc).__name__}: {exc}"[:300]
                span.set_attribute("fallback_reason", fallback_reason)
                if not allow_simulator_fallback:
                    span.status = "error"
                    raise LLMError(f"{requested} call failed: {fallback_reason}") from exc
                served, model = SIMULATOR, DEFAULT_MODELS[SIMULATOR]
                started = time.monotonic()
                result = self._simulate(norm)

            latency_ms = round((time.monotonic() - started) * 1000.0, 2)
            prompt_tokens, completion_tokens = result.prompt_tokens, result.completion_tokens
            observed = prompt_tokens is not None and completion_tokens is not None
            cost = self._cost(served, model, result) if observed else None
            usage_source: Literal["provider", "missing"] = "provider" if observed else "missing"
            # Generation speed excludes time to first token when it is known (streamed calls).
            generation_ms = latency_ms - result.ttft_ms if result.ttft_ms is not None else latency_ms
            tokens_per_sec = (round(completion_tokens / (generation_ms / 1000.0), 1)
                              if completion_tokens is not None and generation_ms > 0 else None)
            truncated = result.finish_reason == "length"
            attributes = {
                "provider": served, "model": model, "simulated": served == SIMULATOR,
                "usage_source": usage_source,
                "prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens,
                "reasoning_tokens": result.reasoning_tokens,
                "ttft_ms": result.ttft_ms, "cost_usd": cost, "truncated": truncated,
                "answered": bool(result.content.strip()), "rate_limit_retries": result.retries,
                "tokens_per_sec": tokens_per_sec,
            }
            for key, value in attributes.items():
                if value is not None:
                    span.set_attribute(key, value)
            if not result.content.strip():
                span.add_event("empty_answer", {"finish_reason": result.finish_reason})

            if recorder is not None:
                recorder.record_call(
                    provider=served, model=model, input_tokens=result.prompt_tokens,
                    output_tokens=result.completion_tokens, latency_ms=Decimal(str(latency_ms)),
                    usage_source=usage_source,
                )

            return LLMResponse(
                content=result.content, model=model, provider=served,
                prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                total_tokens=(prompt_tokens + completion_tokens
                              if prompt_tokens is not None and completion_tokens is not None else None),
                latency_ms=latency_ms, ttft_ms=result.ttft_ms, cost_usd=cost,
                usage_source=usage_source, simulated=served == SIMULATOR,
                requested_provider=requested if served != requested else None,
                fallback_reason=fallback_reason, finish_reason=result.finish_reason,
                reasoning=result.reasoning, reasoning_tokens=result.reasoning_tokens,
                truncated=truncated, rate_limit_retries=result.retries,
                trace_id=span.trace_id, span_id=span.span_id,
            )

    # -- provider selection and execution -------------------------------------------------

    @classmethod
    def configured_providers(cls) -> List[str]:
        """Providers this deployment can actually reach (the UI offers only these)."""
        names: List[str] = [SIMULATOR]
        names += [name for name in PROVIDERS if cls._key(name)]
        try:
            VertexConfig.from_env()
            names.append("vertex")
        except VertexError:
            pass
        if os.environ.get("OLLAMA_BASE_URL"):
            names.append("ollama")
        if os.environ.get("GATEWAY_URL"):
            names.append("gateway")
        return names

    @staticmethod
    def _key(provider: str) -> Optional[str]:
        return next((os.environ[name] for name in PROVIDERS[provider][1] if os.environ.get(name)), None)

    def _resolve(self, provider: Optional[str], model: Optional[str]) -> tuple[str, str]:
        if provider:
            if provider == "anthropic":
                raise LLMError("call Anthropic models through the gateway (provider='gateway') or "
                               "OpenRouter (provider='openrouter', model='anthropic/...')")
            if provider not in DEFAULT_MODELS:
                raise LLMError(f"unknown provider {provider!r}; choose one of {sorted(DEFAULT_MODELS)}")
            return provider, model or DEFAULT_MODELS[provider]
        for name in PROVIDERS:  # keyed providers only: vertex (ambient credentials) is always explicit
            if self._key(name):
                return name, model or DEFAULT_MODELS[name]
        if os.environ.get("OLLAMA_BASE_URL"):
            return "ollama", model or DEFAULT_MODELS["ollama"]
        if os.environ.get("GATEWAY_URL"):
            return "gateway", model or DEFAULT_MODELS["gateway"]
        return SIMULATOR, model or DEFAULT_MODELS[SIMULATOR]

    def _execute(self, messages, provider, model, temperature, max_tokens, timeout, stream) -> _ProviderResult:
        if provider == SIMULATOR:
            return self._simulate(messages)
        headers: Dict[str, str] = {}
        parse_usage = _usage_tokens
        sent_model = model
        if provider == "vertex":
            try:
                base_url, api_key = VertexConfig.from_env().base_url, None
            except VertexError as exc:
                raise LLMError(str(exc)) from exc
            parse_usage, sent_model = vertex_usage, vertex_model_id(model)
        elif provider in PROVIDERS:
            base_url, api_key = PROVIDERS[provider][0], self._key(provider)
            if not api_key:
                raise LLMError(f"{' or '.join(PROVIDERS[provider][1])} is not set")
            if provider == "openrouter":
                headers["X-Title"] = "CostGuard"
        elif provider == "ollama":
            base_url, api_key = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434") + "/v1", None
        else:  # gateway (Bifrost authenticates with a virtual key header)
            base_url, api_key = os.environ.get("GATEWAY_URL", "http://localhost:8080") + "/v1", None
            if os.environ.get("BIFROST_VIRTUAL_KEY"):
                headers["x-bf-vk"] = os.environ["BIFROST_VIRTUAL_KEY"]

        retries = 0
        while True:
            self.pacer.wait(provider)
            try:
                if provider == "vertex":  # cached; refreshed shortly before expiry
                    try:
                        api_key = vertex_tokens.token()
                    except VertexError as exc:
                        raise LLMError(str(exc)) from exc
                result = self._call_openai_compatible(base_url, api_key, messages, sent_model, temperature,
                                                      max_tokens, timeout, stream, extra_headers=headers,
                                                      parse_usage=parse_usage)
                result.retries = retries
                return result
            except _RetryableHTTPError as exc:
                if retries >= MAX_RATE_LIMIT_RETRIES:
                    raise LLMError(f"{exc} after {retries} retries (rate limited)") from exc
                retries += 1
                time.sleep(exc.wait if exc.wait > 0 else min(2 ** retries, MAX_RETRY_WAIT_S))

    def _simulate(self, messages: List[LLMMessage]) -> _ProviderResult:
        content = self.simulator.generate(messages)
        prompt = " ".join(m.content for m in messages)
        return _ProviderResult(content, _sim_tokens(prompt), _sim_tokens(content), ttft_ms=None)

    def _cost(self, provider: str, model: str, result: _ProviderResult) -> Optional[float]:
        prices = self.pricing.as_map() if self.pricing else {}
        price = prices.get((provider, model))
        if price is None or result.prompt_tokens is None or result.completion_tokens is None:
            return None
        call = ModelCall(provider=provider, model=model, input_tokens=result.prompt_tokens,
                         output_tokens=result.completion_tokens)
        from .analysis import _call_cost
        return float(_call_cost(call, prices))

    def _call_openai_compatible(self, base_url, api_key, messages, model, temperature,
                                max_tokens, timeout, stream=False, transport=None,
                                extra_headers=None, parse_usage=None) -> _ProviderResult:
        parse_usage = parse_usage or _usage_tokens
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"Content-Type": "application/json", "User-Agent": "costguard",
                   **(extra_headers or {})}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base_url.rstrip('/')}/chat/completions"
        with httpx.Client(timeout=timeout, transport=transport) as client:
            if not stream:
                resp = client.post(url, json=payload, headers=headers)
                _raise_for_status(resp)
                data = resp.json()
                usage = data.get("usage") or {}
                choice = data["choices"][0]
                message = choice.get("message") or {}  # absent when a thinking model ran out of tokens
                prompt_tokens, completion_tokens = parse_usage(usage)
                return _ProviderResult(
                    content=message.get("content") or "",
                    prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                    ttft_ms=None, finish_reason=choice.get("finish_reason") or "stop",
                    reasoning=_reasoning(message), reasoning_tokens=_reasoning_tokens(usage),
                )

            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            started, ttft, parts, thoughts, usage, finish = time.monotonic(), None, [], [], {}, "stop"
            with client.stream("POST", url, json=payload, headers=headers) as resp:
                if resp.status_code >= 400:
                    resp.read()
                _raise_for_status(resp)
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    chunk = json.loads(body)
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = choice.get("delta") or {}
                        text, thought = delta.get("content"), _reasoning(delta)
                        if (text or thought) and ttft is None:
                            ttft = round((time.monotonic() - started) * 1000.0, 2)
                        if text:
                            parts.append(text)
                        if thought:
                            thoughts.append(thought)
                        finish = choice.get("finish_reason") or finish
            prompt_tokens, completion_tokens = parse_usage(usage)
            return _ProviderResult("".join(parts), prompt_tokens, completion_tokens, ttft, finish,
                                   reasoning="".join(thoughts) or None,
                                   reasoning_tokens=_reasoning_tokens(usage))


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code in RETRY_STATUSES:
        try:
            wait = float(resp.headers.get("retry-after", "0"))
        except ValueError:
            wait = 0.0
        raise _RetryableHTTPError(resp.status_code, min(wait, MAX_RETRY_WAIT_S))
    if resp.status_code >= 400:
        # Keep the provider's explanation (e.g. "model no longer available"); bodies carry no keys.
        try:  # Google returns errors as a JSON list, [{"error": {...}}], not an object
            detail = error_detail(resp.json())
        except ValueError:
            detail = None
        detail = (detail or " ".join(resp.text.split()))[:240]
        raise LLMError(f"HTTP {resp.status_code} from {resp.request.url.host}: {detail}")


def _reasoning(message: Dict[str, Any]) -> Optional[str]:
    # Ollama/OpenRouter/Groq use "reasoning"; DeepSeek-style servers use "reasoning_content".
    value = message.get("reasoning") or message.get("reasoning_content")
    return value if isinstance(value, str) and value else None


def _reasoning_tokens(usage: Dict[str, Any]) -> Optional[int]:
    return _int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens"))


def _usage_tokens(usage: Dict[str, Any]) -> tuple[Optional[int], Optional[int]]:
    return _int(usage.get("prompt_tokens")), _int(usage.get("completion_tokens"))


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# Global singleton client (no pricing: cost is None unless a catalog is supplied)
default_llm_client = LLMClient()
