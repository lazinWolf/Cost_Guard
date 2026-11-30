"""Where the runner and the investigator send chat requests: the model gateway, or Vertex directly.

Provider "vertex" is called directly on Google Vertex AI's OpenAI-compatible endpoint with the pod's
own Workload Identity token (no Bifrost, no API key; see vertex.py). Every other provider goes
through GATEWAY_URL (Bifrost by default) as `provider/model`, authenticated by BIFROST_VIRTUAL_KEY.
Usage from Vertex is the provider's own report ("provider"); usage from the gateway is "gateway".
"""

import os
from typing import Any, Literal

import httpx

from .vertex import VertexAuth, VertexConfig, vertex_model_id, vertex_usage

VERTEX = "vertex"


def gateway_headers() -> dict:
    key = os.environ.get("BIFROST_VIRTUAL_KEY", "")
    return {"Content-Type": "application/json", **({"x-bf-vk": key} if key else {})}


def open_client(provider: str) -> httpx.Client:
    """An httpx client whose base URL and auth fit `provider`; post to chat_target(...)[0]."""
    if provider == VERTEX:
        return httpx.Client(base_url=VertexConfig.from_env().base_url, auth=VertexAuth(),
                            headers={"Content-Type": "application/json"})
    return httpx.Client(base_url=os.environ.get("GATEWAY_URL") or "http://bifrost:8080",
                        headers=gateway_headers())


def chat_target(provider: str, model: str) -> tuple[str, str]:
    """(request path, model id to send) for a provider/model."""
    if provider == VERTEX:
        return "/chat/completions", vertex_model_id(model)
    return "/v1/chat/completions", f"{provider}/{model}"


def usage_source(provider: str) -> Literal["provider", "gateway"]:
    return "provider" if provider == VERTEX else "gateway"


def usage_tokens(provider: str, usage: Any) -> tuple[int | None, int | None]:
    """(input, output) token counts, or (None, None) when the response does not prove them."""
    if provider == VERTEX:
        return vertex_usage(usage)
    if not isinstance(usage, dict):
        return None, None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if all(type(value) is int and value >= 0 for value in (prompt, completion)):
        return prompt, completion
    return None, None
