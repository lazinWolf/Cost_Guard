"""Google Vertex AI (Gemini, Model Garden) through its OpenAI-compatible endpoint, without API keys.

Credentials are OAuth access tokens, never keys:
- on GKE (Workload Identity) and other Google Cloud runtimes, from the metadata server;
- on a developer machine, from `gcloud auth print-access-token`.
Tokens are cached until shortly before they expire; nothing is written to disk or logged.

Configuration (environment):
- VERTEX_PROJECT (or GOOGLE_CLOUD_PROJECT): the Google Cloud project that is billed;
- VERTEX_LOCATION: `global` (default) or a region such as `asia-south1`. Not every model is served
  everywhere, and regional endpoints list a different price than `global`.

Usage evidence. Vertex reports usage as prompt_tokens / completion_tokens / total_tokens plus, for
thinking models, completion_tokens_details.reasoning_tokens. Reasoning tokens are billed as output
but are NOT inside completion_tokens, and completion_tokens is omitted when it is zero (an answer
cut off while still thinking). `vertex_usage` therefore counts billed output only when the
provider's own total reconciles exactly, and otherwise reports usage as missing rather than guess.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

import httpx

METADATA_TOKEN_PATH = "/computeMetadata/v1/instance/service-accounts/default/token"
TOKEN_REFRESH_MARGIN_S = 120.0     # refresh this long before the token expires
GCLOUD_TOKEN_TTL_S = 900.0         # gcloud does not report expiry; its tokens last about an hour
DEFAULT_LOCATION = "global"
_PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,99}$")
_LOCATION = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


class VertexError(RuntimeError):
    """Vertex is not configured, or no credentials could be obtained."""


@dataclass(frozen=True)
class VertexConfig:
    project: str
    location: str = DEFAULT_LOCATION

    @classmethod
    def from_env(cls) -> "VertexConfig":
        project = os.environ.get("VERTEX_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT") or ""
        location = os.environ.get("VERTEX_LOCATION") or DEFAULT_LOCATION
        if not project:
            raise VertexError("VERTEX_PROJECT (or GOOGLE_CLOUD_PROJECT) is not set")
        if not _PROJECT.match(project):
            raise VertexError("VERTEX_PROJECT is not a valid project id")
        if not _LOCATION.match(location):
            raise VertexError("VERTEX_LOCATION is not a valid location")
        return cls(project, location)

    @property
    def host(self) -> str:
        return "aiplatform.googleapis.com" if self.location == "global" else f"{self.location}-aiplatform.googleapis.com"

    @property
    def base_url(self) -> str:
        """OpenAI-compatible base; append /chat/completions."""
        return (f"https://{self.host}/v1/projects/{self.project}"
                f"/locations/{self.location}/endpoints/openapi")


def vertex_model_id(model: str) -> str:
    """Vertex wants a publisher prefix: `gemini-3.5-flash-lite` is `google/gemini-3.5-flash-lite`.

    A model that already names its publisher (`meta/llama-...`) is passed through unchanged.
    """
    return model if "/" in model else f"google/{model}"


# -- access tokens ------------------------------------------------------------------------------

def _fetch_token() -> Tuple[str, float]:
    """Return (access token, seconds it stays valid)."""
    host = os.environ.get("GCE_METADATA_HOST") or "metadata.google.internal"
    try:
        resp = httpx.get(f"http://{host}{METADATA_TOKEN_PATH}", headers={"Metadata-Flavor": "Google"},
                         timeout=3.0)
    except httpx.TransportError:
        return _gcloud_token()  # not on Google Cloud: use the developer's gcloud login
    if resp.status_code != 200:
        raise VertexError(f"metadata server refused a token (HTTP {resp.status_code}); "
                          "check Workload Identity and the service account binding")
    try:
        body = resp.json()
        return str(body["access_token"]), float(body["expires_in"])
    except (ValueError, KeyError, TypeError) as exc:
        raise VertexError("metadata server returned an unexpected token response") from exc


def _gcloud_token() -> Tuple[str, float]:
    exe = shutil.which("gcloud")
    if exe is None:
        raise VertexError("no Google credentials: the metadata server is unreachable and gcloud is not installed")
    try:
        out = subprocess.run([exe, "auth", "print-access-token"], capture_output=True, text=True,
                             timeout=30, check=True).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        raise VertexError("gcloud auth print-access-token failed; run `gcloud auth login`") from exc
    if not out:
        raise VertexError("gcloud returned no access token")
    return out, GCLOUD_TOKEN_TTL_S


class TokenSource:
    """Thread-safe token cache: one fetch serves every caller until shortly before expiry."""

    def __init__(self, fetch: Callable[[], Tuple[str, float]] = _fetch_token,
                 clock: Callable[[], float] = time.monotonic):
        self._fetch, self._clock = fetch, clock
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._expires_at = 0.0

    def token(self) -> str:
        with self._lock:
            now = self._clock()
            if self._token is None or now >= self._expires_at - TOKEN_REFRESH_MARGIN_S:
                token, ttl = self._fetch()
                self._token, self._expires_at = token, now + ttl
            return self._token


tokens = TokenSource()


class VertexAuth(httpx.Auth):
    """httpx auth that attaches a fresh-enough bearer token to every request."""

    def __init__(self, source: Optional[TokenSource] = None):
        self.source = source or tokens

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.source.token()}"
        yield request


# -- usage evidence -----------------------------------------------------------------------------

def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def vertex_usage(usage: Optional[Dict[str, Any]]) -> Tuple[Optional[int], Optional[int]]:
    """(input_tokens, billed output_tokens) from a Vertex `usage` object, or (None, None).

    Billed output is completion_tokens plus reasoning_tokens. A missing completion_tokens counts
    as zero only when total_tokens == prompt + reasoning, i.e. when the provider's total proves it.
    Anything that does not reconcile is treated as missing usage, never estimated.
    """
    usage = usage if isinstance(usage, dict) else {}
    prompt, total = _count(usage.get("prompt_tokens")), _count(usage.get("total_tokens"))
    completion = _count(usage.get("completion_tokens"))
    details = usage.get("completion_tokens_details")
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    if prompt is None:
        return None, None
    if total is None:
        # No total to reconcile against: only a plain completion count (no hidden reasoning) is exact.
        return (prompt, completion) if completion is not None and reasoning is None else (None, None)
    output = total - prompt
    if output < 0 or output != (completion or 0) + (reasoning or 0):
        return None, None
    return prompt, output


def error_detail(body: Any) -> Optional[str]:
    """Message from a Google error body, which is `{"error": {...}}` or a LIST `[{"error": {...}}]`."""
    item = body[0] if isinstance(body, list) and body else body
    error = item.get("error") if isinstance(item, dict) else None
    if not isinstance(error, dict):
        return None
    status, message = error.get("status"), error.get("message")
    parts = [str(part) for part in (status, message) if part]
    return ": ".join(parts) or None
