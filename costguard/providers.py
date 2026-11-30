"""Every model provider CostGuard can call, in one table, for every caller.

The LLM client (RAG workload, chat API, Observability), the experiment runner and the investigator
all resolve providers here, so a provider is reached, paced and accounted for the same way
everywhere:

- openai, gemini, groq, openrouter: hosted, with an API key from the environment;
- vertex: Google Vertex AI with the pod's Workload Identity (or gcloud locally), no key;
- ollama: a local model server at OLLAMA_BASE_URL;
- gateway: any other OpenAI-compatible endpoint at GATEWAY_URL (LiteLLM, vLLM, a self-run
  Bifrost...), with GATEWAY_API_KEY as the bearer token when set. Models are sent as named;
- simulator: the offline simulator, served in-process (see simulator.py).

Anthropic models: via openrouter (`anthropic/...`) or a gateway.
Usage is the provider's own report ("provider"); through a gateway it is "gateway".
"""

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple

import httpx

from . import simulator
from .simulator import SIMULATOR
from .vertex import VertexAuth, VertexConfig, VertexError, vertex_model_id, vertex_usage

KEYED = {
    # name: (base URL, API-key env vars in order of preference)
    "openai": ("https://api.openai.com/v1", ("OPENAI_API_KEY",)),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", ("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "groq": ("https://api.groq.com/openai/v1", ("GROQ_API_KEY",)),
    "openrouter": ("https://openrouter.ai/api/v1", ("OPENROUTER_API_KEY",)),
}
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-20b",
                  "openrouter": "nvidia/nemotron-3.5-lightning:free", "vertex": "gemini-3.5-flash-lite",
                  "ollama": "llama3", "gateway": "gpt-4o-mini", SIMULATOR: simulator.DEFAULT_MODEL}
NAMES = tuple(DEFAULT_MODELS)
CHAT_PATH = "/chat/completions"
# Seconds between calls per provider; free tiers allow roughly 30 (Groq), 10-15 (Gemini) and
# 20 (OpenRouter) requests per minute. Override with COSTGUARD_MIN_INTERVAL_<PROVIDER>.
DEFAULT_MIN_INTERVAL = {"groq": 2.5, "gemini": 6.5, "openrouter": 3.5}
MAX_RATE_LIMIT_RETRIES = 4
MAX_RETRY_WAIT_S = 60.0


class ProviderError(RuntimeError):
    """The provider is unknown or not configured in this deployment."""


def api_key(provider: str) -> Optional[str]:
    names = KEYED[provider][1] if provider in KEYED else ()
    return next((os.environ[name] for name in names if os.environ.get(name)), None)


def configured() -> List[str]:
    """Providers this deployment can actually reach (the UI offers only these)."""
    names: List[str] = [SIMULATOR]
    names += [name for name in KEYED if api_key(name)]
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


@dataclass(frozen=True)
class Endpoint:
    """Where and how to send an OpenAI-compatible chat request: post to base_url + CHAT_PATH."""
    base_url: str
    headers: Dict[str, str] = field(default_factory=dict)
    auth: Optional[httpx.Auth] = None
    transport: Optional[httpx.BaseTransport] = None


def endpoint(provider: str) -> Endpoint:
    if provider == SIMULATOR:
        return Endpoint("http://simulator.invalid/v1", transport=simulator.transport())
    if provider == "vertex":
        try:
            return Endpoint(VertexConfig.from_env().base_url, auth=VertexAuth())
        except VertexError as exc:
            raise ProviderError(str(exc)) from exc
    if provider in KEYED:
        key = api_key(provider)
        if not key:
            raise ProviderError(f"{' or '.join(KEYED[provider][1])} is not set")
        headers = {"Authorization": f"Bearer {key}"}
        if provider == "openrouter":
            headers["X-Title"] = "CostGuard"
        return Endpoint(KEYED[provider][0], headers)
    if provider == "ollama":
        return Endpoint(os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/") + "/v1")
    if provider == "gateway":
        url = os.environ.get("GATEWAY_URL")
        if not url:
            raise ProviderError("GATEWAY_URL is not set")
        key = os.environ.get("GATEWAY_API_KEY")
        return Endpoint(url.rstrip("/") + "/v1", {"Authorization": f"Bearer {key}"} if key else {})
    if provider == "anthropic":
        raise ProviderError("call Anthropic models through openrouter (model 'anthropic/...') or a gateway")
    raise ProviderError(f"unknown provider {provider!r}; choose one of {sorted(NAMES)}")


def open_client(provider: str) -> httpx.Client:
    """An httpx client for `provider`; post chat requests with post_chat()."""
    target = endpoint(provider)
    return httpx.Client(base_url=target.base_url, auth=target.auth, transport=target.transport,
                        headers={"Content-Type": "application/json", "User-Agent": "costguard",
                                 **target.headers})


def model_id(provider: str, model: str) -> str:
    """The model name to send (Vertex needs its publisher prefix)."""
    return vertex_model_id(model) if provider == "vertex" else model


def usage_source(provider: str) -> Literal["provider", "gateway"]:
    return "gateway" if provider == "gateway" else "provider"


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def usage_tokens(provider: str, usage: Any) -> Tuple[Optional[int], Optional[int]]:
    """(input, output) token counts, or (None, None) when the response does not prove them."""
    if provider == "vertex":
        return vertex_usage(usage)
    if not isinstance(usage, dict):
        return None, None
    prompt, completion = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    return (prompt, completion) if prompt is not None and completion is not None else (None, None)


class Pacer:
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


pacer = Pacer()


def retry_wait(response: httpx.Response, retries: int) -> float:
    """Seconds to wait before retrying a rate-limited response (Retry-After, else backoff)."""
    try:
        wait = float(response.headers.get("retry-after", "0"))
    except ValueError:
        wait = 0.0
    return min(wait, MAX_RETRY_WAIT_S) if wait > 0 else min(2.0 ** retries, MAX_RETRY_WAIT_S)


def post_chat(client: httpx.Client, provider: str, payload: Dict[str, Any], timeout: float) -> httpx.Response:
    """Post one chat request, paced per provider. HTTP 429 (rejected, not billed) is retried;
    nothing else is, so a recorded call is never silently replayed."""
    retries = 0
    while True:
        pacer.wait(provider)
        response = client.post(CHAT_PATH, json=payload, timeout=timeout)
        if response.status_code != 429 or retries >= MAX_RATE_LIMIT_RETRIES:
            return response
        retries += 1
        time.sleep(retry_wait(response, retries))
