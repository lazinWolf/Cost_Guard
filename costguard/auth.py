"""Optional single-account login for internet-facing deployments.

Off unless COSTGUARD_AUTH_PASSWORD is set (local runs, Compose, kind and tests are unchanged).
When on, every route except the health probes and the login page needs either:
  - a session cookie from /login (browsers; signed, HttpOnly, SameSite=Lax, 12 hours), or
  - HTTP Basic auth (scripts: curl -u admin:PASSWORD ...).
The account name is COSTGUARD_AUTH_USER (default "admin"). Sessions are signed with a key derived
from the password, so every replica accepts them and changing the password signs everyone out.
Failed sign-ins are throttled per client address.
"""

import base64
import hashlib
import hmac
import os
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

SESSION_COOKIE = "costguard_session"
SESSION_SECONDS = 12 * 3600
# Load balancer health checks and Kubernetes probes must not need credentials.
OPEN_PATHS = frozenset({"/health", "/api/v1/ready", "/login"})
MAX_FAILURES = 10
FAILURE_WINDOW_SECONDS = 15 * 60

_failures: Dict[str, Deque[float]] = defaultdict(deque)


def credentials() -> Optional[tuple[str, str]]:
    password = os.getenv("COSTGUARD_AUTH_PASSWORD", "")
    return (os.getenv("COSTGUARD_AUTH_USER") or "admin", password) if password else None


def enabled() -> bool:
    return credentials() is not None


def _key(password: str) -> bytes:
    return hashlib.sha256(b"costguard-session\0" + password.encode()).digest()


def _sign(user: str, expires: int, password: str) -> str:
    return hmac.new(_key(password), f"{user}:{expires}".encode(), hashlib.sha256).hexdigest()


def check_password(user: str, password: str) -> bool:
    expected = credentials()
    if expected is None:
        return False
    user_ok = hmac.compare_digest(user.encode(), expected[0].encode())
    password_ok = hmac.compare_digest(password.encode(), expected[1].encode())
    return user_ok and password_ok


def session_cookie(user: str) -> str:
    expected = credentials()
    assert expected is not None
    expires = int(time.time()) + SESSION_SECONDS
    return f"{user}:{expires}:{_sign(user, expires, expected[1])}"


def _valid_session(value: str) -> bool:
    expected = credentials()
    try:
        user, expires_text, signature = value.rsplit(":", 2)
        expires = int(expires_text)
    except ValueError:
        return False
    if expected is None or user != expected[0] or expires < time.time():
        return False
    return hmac.compare_digest(signature, _sign(user, expires, expected[1]))


def _valid_basic(header: str) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        user, _, password = base64.b64decode(encoded, validate=True).decode().partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    return check_password(user, password)


def client_address(request: Request) -> str:
    # Google's load balancer appends "<client>, <load balancer>" to X-Forwarded-For; anything
    # before those was supplied by the caller and is not trusted.
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    if len(forwarded) >= 2:
        return forwarded[-2]
    return request.client.host if request.client else "unknown"


def throttled(address: str) -> bool:
    attempts = _failures[address]
    cutoff = time.monotonic() - FAILURE_WINDOW_SECONDS
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    return len(attempts) >= MAX_FAILURES


def record_failure(address: str) -> None:
    _failures[address].append(time.monotonic())


def is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def safe_next(target: Optional[str]) -> str:
    # Only same-site paths, so the login page cannot be used as an open redirect.
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target


async def require_login(request: Request, call_next) -> Response:
    if not enabled() or request.url.path in OPEN_PATHS:
        return await call_next(request)
    if _valid_session(request.cookies.get(SESSION_COOKIE, "")):
        return await call_next(request)
    header = request.headers.get("authorization", "")
    if header:
        address = client_address(request)
        if throttled(address):
            return JSONResponse({"detail": "too many failed sign-ins; try again later"}, 429)
        if _valid_basic(header):
            return await call_next(request)
        record_failure(address)
    wants_page = request.method == "GET" and "text/html" in request.headers.get("accept", "")
    if wants_page:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?next={quote(target)}", 303)
    return JSONResponse({"detail": "authentication required"}, 401,
                        headers={"WWW-Authenticate": 'Basic realm="CostGuard"'})


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
}


async def security_headers(request: Request, call_next) -> Response:
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if is_https(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response
