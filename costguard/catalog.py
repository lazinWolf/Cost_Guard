"""The models a person can pick in the UI, grouped by connected provider, with known list prices.

Sources, in order: the cited price catalogs in examples/ (each entry is a model someone priced),
each provider's default model, and for Ollama the models actually installed on the server. Only
connected providers are offered; anything else can still be typed as provider/model.
"""

import json
import time
from pathlib import Path

import httpx

from . import providers
from .simulator import DEFAULT_MODEL, SCRIPTED_ANALYST

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
CATALOG_FILES = ("pricing_vertex.json", "pricing_live.json", "pricing.json")
PROVIDER_LABELS = {
    "vertex": "Google Vertex AI", "gemini": "Google Gemini API", "openai": "OpenAI", "groq": "Groq",
    "openrouter": "OpenRouter", "ollama": "Ollama (local)", "gateway": "Gateway",
    "simulator": "Offline simulator (no model called)",
}
_OLLAMA_CACHE: dict[str, tuple[float, list[str]]] = {}


def _priced() -> dict[tuple[str, str], dict]:
    prices: dict[tuple[str, str], dict] = {}
    for name in CATALOG_FILES:
        try:
            catalog = json.loads((EXAMPLES / name).read_text())
        except (OSError, ValueError):
            continue
        for entry in catalog.get("entries", []):
            key = (entry["provider"], entry["model"])
            prices.setdefault(key, {"version": catalog["version"], "source": catalog.get("source", ""),
                                    "input": entry["input_per_million_usd"],
                                    "output": entry["output_per_million_usd"]})
    return prices


def _ollama_models() -> list[str]:
    """Models installed on the Ollama server (cached for a minute; empty if it cannot be reached)."""
    try:
        base = providers.endpoint("ollama").base_url.removesuffix("/v1")
    except providers.ProviderError:
        return []
    cached = _OLLAMA_CACHE.get(base)
    if cached and time.monotonic() - cached[0] < 60:
        return cached[1]
    try:
        tags = httpx.get(f"{base}/api/tags", timeout=1.5).json()
        names = sorted(model["name"] for model in tags.get("models", []))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        names = []
    _OLLAMA_CACHE[base] = (time.monotonic(), names)
    return names


def groups(purpose: str = "workload") -> list[dict]:
    """Connected providers and their models, for a picker.

    purpose "analyst" offers the scripted analyst fixture instead of the plain simulator model.
    """
    prices = _priced()
    connected = providers.configured()
    result = []
    for provider in connected:
        names = [model for (p, model) in prices if p == provider]
        if provider == "ollama":
            names += _ollama_models()
        if provider == "simulator":
            names = [SCRIPTED_ANALYST] if purpose == "analyst" else [DEFAULT_MODEL]
        default = providers.DEFAULT_MODELS.get(provider)
        if default and provider not in {"simulator", "ollama"}:
            names.append(default)
        seen: list[str] = []
        for name in names:
            if name not in seen:
                seen.append(name)
        price_of = {name: prices.get((provider, name)) for name in seen}
        if provider == "simulator":
            price_of = {name: price_of.get(name) or {"version": "simulator-demo", "source": "offline simulator",
                                                     "input": 0, "output": 0} for name in seen}
        result.append({
            "provider": provider, "label": PROVIDER_LABELS.get(provider, provider),
            "models": [{"id": f"{provider}/{name}", "model": name, "price": price_of[name]} for name in seen],
        })
    return result


def flat(purpose: str = "workload") -> list[dict]:
    return [{"provider": group["provider"], **model} for group in groups(purpose) for model in group["models"]]
