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
Providers are defined once in providers.py, shared with the experiment runner and the investigator.
Anthropic models are reached through OpenRouter or a gateway (GATEWAY_URL, any OpenAI-compatible endpoint).
Google Vertex AI ("vertex": Gemini and Model Garden) needs no API key: it uses OAuth tokens from
Workload Identity or gcloud (see vertex.py). It is never chosen automatically; ask for it explicitly.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Sequence, get_args

import httpx

from .models import ModelCall, PricingCatalog
from .observability import tracer
from . import simulator
from .providers import (DEFAULT_MODELS, KEYED as PROVIDERS, MAX_RATE_LIMIT_RETRIES, MAX_RETRY_WAIT_S,
                        ProviderError, api_key, configured, endpoint, model_id,
                        pacer, usage_source as provider_usage_source, usage_tokens)
from .simulator import SIMULATOR
from .vertex import error_detail

if TYPE_CHECKING:
    from .hook import CaseRecorder

ProviderName = Literal["openai", "gemini", "groq", "openrouter", "vertex", "ollama", "gateway", "simulator"]
assert set(get_args(ProviderName)) == set(DEFAULT_MODELS), "ProviderName must list every provider"
RETRY_STATUSES = {429, 503}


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
    usage_source: str  # "provider" | "gateway" | "missing"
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


_sim_tokens = simulator.sim_tokens


class OfflineSimulator:
    """Deterministic stand-in model for offline demos and tests. It performs no reasoning."""

    def generate(self, messages: List[LLMMessage]) -> str:
        return simulator.answer([{"role": m.role, "content": m.content} for m in messages])


class LLMClient:
    """Unified client. Spans carry provider, usage source, cost and simulation flags."""

    def __init__(self, pricing: Optional[PricingCatalog] = None):
        self.pricing = pricing
        self.simulator = OfflineSimulator()
        self.pacer = pacer  # shared with the runner and investigator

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
            usage_source: Literal["provider", "gateway", "missing"] = (
                provider_usage_source(served) if observed else "missing")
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
        return configured()

    @staticmethod
    def _key(provider: str) -> Optional[str]:
        return api_key(provider)

    def _resolve(self, provider: Optional[str], model: Optional[str]) -> tuple[str, str]:
        if provider:
            if provider == "anthropic":
                raise LLMError("call Anthropic models through OpenRouter (provider='openrouter', "
                               "model='anthropic/...') or a gateway (provider='gateway')")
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
        try:
            target = endpoint(provider)
        except ProviderError as exc:
            raise LLMError(str(exc)) from exc
        sent_model = model_id(provider, model)

        def parse_usage(usage):
            return usage_tokens(provider, usage)

        retries = 0
        while True:
            self.pacer.wait(provider)
            try:
                result = self._call_openai_compatible(target.base_url, None, messages, sent_model, temperature,
                                                      max_tokens, timeout, stream, extra_headers=target.headers,
                                                      parse_usage=parse_usage, auth=target.auth)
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
                                extra_headers=None, parse_usage=None, auth=None) -> _ProviderResult:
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
        with httpx.Client(timeout=timeout, transport=transport, auth=auth) as client:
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
