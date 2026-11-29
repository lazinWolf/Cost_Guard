"""
CostGuard LLM client: one interface over OpenAI-compatible providers, with honest evidence.

Every response says where its numbers came from:
- token counts are the provider's own `usage` (usage_source="provider"), or missing;
- cost comes from a PricingCatalog, or is None when the model is unpriced;
- TTFT is measured only on streamed calls (None otherwise);
- the offline simulator is a labelled provider ("simulator"), never presented as a live model.

Passing a `hook.CaseRecorder` records each call into an ExecutionArtifact case, so the same
calls can be compared and gated by the economic engine.
Anthropic models are reached through the gateway (GATEWAY_URL, e.g. Bifrost).
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Optional

import httpx

from .models import ModelCall, PricingCatalog
from .observability import tracer

if TYPE_CHECKING:
    from .hook import CaseRecorder

SIMULATOR = "simulator"
PROVIDERS = {
    # name: (base URL, API-key env var or None)
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
}
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-1.5-flash", "groq": "llama-3.3-70b-versatile",
                  "ollama": "llama3", "gateway": "gpt-4o-mini", SIMULATOR: "offline-simulator"}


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
    trace_id: Optional[str] = None
    span_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class _ProviderResult:
    content: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    ttft_ms: Optional[float]
    finish_reason: str = "stop"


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


class LLMClient:
    """Unified client. Spans carry provider, usage source, cost and simulation flags."""

    def __init__(self, pricing: Optional[PricingCatalog] = None):
        self.pricing = pricing
        self.simulator = OfflineSimulator()

    def chat_completion(
        self,
        messages: List[Dict[str, str] | LLMMessage],
        model: Optional[str] = None,
        provider: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
        timeout: float = 30.0,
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

        started = time.monotonic()
        with tracer.start_span(f"llm:{requested}:{model}", kind="llm",
                               attributes={"provider": requested, "model": model,
                                           "max_tokens": max_tokens}) as span:
            served, fallback_reason = requested, None
            try:
                result = self._execute(norm, requested, model, temperature, max_tokens, timeout, stream)
            except Exception as exc:
                fallback_reason = f"{type(exc).__name__}: {exc}"[:300]
                span.set_attribute("fallback_reason", fallback_reason)
                if not allow_simulator_fallback:
                    span.status = "error"
                    raise LLMError(f"{requested} call failed: {fallback_reason}") from exc
                served, model = SIMULATOR, DEFAULT_MODELS[SIMULATOR]
                result = self._simulate(norm)

            latency_ms = round((time.monotonic() - started) * 1000.0, 2)
            observed = result.prompt_tokens is not None and result.completion_tokens is not None
            cost = self._cost(served, model, result) if observed else None
            attributes = {
                "provider": served, "model": model, "simulated": served == SIMULATOR,
                "usage_source": "provider" if observed else "missing",
                "prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens,
                "ttft_ms": result.ttft_ms, "cost_usd": cost,
                "tokens_per_sec": (round(result.completion_tokens / (latency_ms / 1000.0), 1)
                                   if observed and latency_ms > 0 else None),
            }
            for key, value in attributes.items():
                if value is not None:
                    span.set_attribute(key, value)

            if recorder is not None:
                recorder.record_call(
                    provider=served, model=model, input_tokens=result.prompt_tokens,
                    output_tokens=result.completion_tokens, latency_ms=Decimal(str(latency_ms)),
                    usage_source="provider" if observed else "missing",
                )

            return LLMResponse(
                content=result.content, model=model, provider=served,
                prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                total_tokens=(result.prompt_tokens + result.completion_tokens) if observed else None,
                latency_ms=latency_ms, ttft_ms=result.ttft_ms, cost_usd=cost,
                usage_source=attributes["usage_source"], simulated=served == SIMULATOR,
                requested_provider=requested if served != requested else None,
                fallback_reason=fallback_reason, finish_reason=result.finish_reason,
                trace_id=span.trace_id, span_id=span.span_id,
            )

    # -- provider selection and execution -------------------------------------------------

    def _resolve(self, provider: Optional[str], model: Optional[str]) -> tuple[str, str]:
        if provider:
            if provider == "anthropic":
                raise LLMError("call Anthropic models through the gateway: provider='gateway' with GATEWAY_URL")
            if provider not in DEFAULT_MODELS:
                raise LLMError(f"unknown provider {provider!r}; choose one of {sorted(DEFAULT_MODELS)}")
            return provider, model or DEFAULT_MODELS[provider]
        for name, (_, key) in PROVIDERS.items():
            if os.environ.get(key):
                return name, model or DEFAULT_MODELS[name]
        if os.environ.get("OLLAMA_BASE_URL"):
            return "ollama", model or DEFAULT_MODELS["ollama"]
        if os.environ.get("GATEWAY_URL"):
            return "gateway", model or DEFAULT_MODELS["gateway"]
        return SIMULATOR, model or DEFAULT_MODELS[SIMULATOR]

    def _execute(self, messages, provider, model, temperature, max_tokens, timeout, stream) -> _ProviderResult:
        if provider == SIMULATOR:
            return self._simulate(messages)
        if provider in PROVIDERS:
            base_url, key_env = PROVIDERS[provider]
            api_key = os.environ.get(key_env)
            if not api_key:
                raise LLMError(f"{key_env} is not set")
        elif provider == "ollama":
            base_url, api_key = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434") + "/v1", "ollama"
        else:  # gateway (Bifrost authenticates with a virtual key header)
            base_url = os.environ.get("GATEWAY_URL", "http://localhost:8080") + "/v1"
            key = os.environ.get("BIFROST_VIRTUAL_KEY", "")
            return self._call_openai_compatible(base_url, None, messages, model, temperature, max_tokens,
                                                timeout, stream, extra_headers={"x-bf-vk": key} if key else None)
        return self._call_openai_compatible(base_url, api_key, messages, model, temperature,
                                            max_tokens, timeout, stream)

    def _simulate(self, messages: List[LLMMessage]) -> _ProviderResult:
        content = self.simulator.generate(messages)
        prompt = " ".join(m.content for m in messages)
        return _ProviderResult(content, _sim_tokens(prompt), _sim_tokens(content), ttft_ms=None)

    def _cost(self, provider: str, model: str, result: _ProviderResult) -> Optional[float]:
        prices = self.pricing.as_map() if self.pricing else {}
        price = prices.get((provider, model))
        if price is None:
            return None
        call = ModelCall(provider=provider, model=model, input_tokens=result.prompt_tokens,
                         output_tokens=result.completion_tokens)
        from .analysis import _call_cost
        return float(_call_cost(call, prices))

    def _call_openai_compatible(self, base_url, api_key, messages, model, temperature,
                                max_tokens, timeout, stream=False, transport=None,
                                extra_headers=None) -> _ProviderResult:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"Content-Type": "application/json", **(extra_headers or {})}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base_url.rstrip('/')}/chat/completions"
        with httpx.Client(timeout=timeout, transport=transport) as client:
            if not stream:
                resp = client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                usage = data.get("usage") or {}
                choice = data["choices"][0]
                return _ProviderResult(
                    content=choice["message"].get("content") or "",
                    prompt_tokens=_int(usage.get("prompt_tokens")),
                    completion_tokens=_int(usage.get("completion_tokens")),
                    ttft_ms=None, finish_reason=choice.get("finish_reason") or "stop",
                )

            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            started, ttft, parts, usage, finish = time.monotonic(), None, [], {}, "stop"
            with client.stream("POST", url, json=payload, headers=headers) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    chunk = json.loads(body)
                    usage = chunk.get("usage") or usage
                    for choice in chunk.get("choices") or []:
                        delta = (choice.get("delta") or {}).get("content")
                        if delta:
                            if ttft is None:
                                ttft = round((time.monotonic() - started) * 1000.0, 2)
                            parts.append(delta)
                        finish = choice.get("finish_reason") or finish
            return _ProviderResult("".join(parts), _int(usage.get("prompt_tokens")),
                                   _int(usage.get("completion_tokens")), ttft, finish)


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# Global singleton client (no pricing: cost is None unless a catalog is supplied)
default_llm_client = LLMClient()
