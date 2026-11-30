"""Spending guardrails for paid model calls.

A deployment reachable from the internet should not let one caller (or a leaked password) run up
the model bill. Work on the offline simulator costs nothing and is never limited. For real
providers:

* a run has at most COSTGUARD_MAX_CASES_PER_RUN questions and COSTGUARD_MAX_OUTPUT_TOKENS per answer;
* at most COSTGUARD_MAX_ACTIVE_RUNS paid runs are queued or running at once;
* at most COSTGUARD_MAX_RUNS_PER_HOUR paid runs and COSTGUARD_MAX_INVESTIGATIONS_PER_HOUR paid
  investigations start per hour (counted in Postgres, so every API replica shares the budget);
* at most COSTGUARD_MAX_CHATS_PER_MINUTE paid chat calls per API process.

Set a limit to 0 to switch it off. Refusals are HTTP 429 (rate) or 422 (size) with a plain reason.
"""

import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Deque, Optional

from fastapi import HTTPException

from .llm import SIMULATOR

DEFAULTS = {
    "COSTGUARD_MAX_CASES_PER_RUN": 50,
    "COSTGUARD_MAX_OUTPUT_TOKENS": 4096,
    "COSTGUARD_MAX_ACTIVE_RUNS": 3,
    "COSTGUARD_MAX_RUNS_PER_HOUR": 20,
    "COSTGUARD_MAX_INVESTIGATIONS_PER_HOUR": 6,
    "COSTGUARD_MAX_CHATS_PER_MINUTE": 10,
}


def limit(name: str) -> int:
    """The configured limit (0 means off). Read on every call so tests and operators can change it."""
    try:
        return max(0, int(os.environ.get(name, DEFAULTS[name])))
    except ValueError:
        return DEFAULTS[name]


def _too_many(what: str, count: int, cap: int, window: str) -> HTTPException:
    return HTTPException(429, f"Spending limit: {count} {what} {window} already (the limit is {cap}). "
                              "Wait and try again, or use the offline simulator, which is never limited.")


def check_run(spec) -> None:
    """Refuse a paid run that is too large or would exceed the shared run budget."""
    if spec.provider == SIMULATOR:
        return
    cases, tokens = limit("COSTGUARD_MAX_CASES_PER_RUN"), limit("COSTGUARD_MAX_OUTPUT_TOKENS")
    if cases and len(spec.cases) > cases:
        raise HTTPException(422, f"Spending limit: a run on a real model can have at most {cases} questions "
                                 f"(this one has {len(spec.cases)}).")
    if tokens and spec.limits.max_output_tokens > tokens:
        raise HTTPException(422, f"Spending limit: at most {tokens} output tokens per answer on a real model "
                                 f"(this run asks for {spec.limits.max_output_tokens}).")
    from . import db  # imported here so the module loads without a database driver

    counts = db.count_paid_work(datetime.now(timezone.utc) - timedelta(hours=1))
    active, hourly = limit("COSTGUARD_MAX_ACTIVE_RUNS"), limit("COSTGUARD_MAX_RUNS_PER_HOUR")
    if active and counts["active_jobs"] >= active:
        raise _too_many("paid runs", counts["active_jobs"], active, "are queued or running")
    if hourly and counts["recent_jobs"] >= hourly:
        raise _too_many("paid runs", counts["recent_jobs"], hourly, "started in the last hour")


def check_investigation(analyst_provider: str) -> None:
    if analyst_provider == SIMULATOR:
        return
    hourly = limit("COSTGUARD_MAX_INVESTIGATIONS_PER_HOUR")
    if not hourly:
        return
    from . import db

    recent = db.count_paid_work(datetime.now(timezone.utc) - timedelta(hours=1))["recent_investigations"]
    if recent >= hourly:
        raise _too_many("paid investigations", recent, hourly, "started in the last hour")


class _Window:
    """Calls in the last `seconds`, per process."""

    def __init__(self, seconds: float = 60.0):
        self.seconds = seconds
        self.calls: Deque[float] = deque()
        self.lock = threading.Lock()

    def admit(self, cap: int, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        with self.lock:
            while self.calls and now - self.calls[0] >= self.seconds:
                self.calls.popleft()
            if len(self.calls) >= cap:
                return False
            self.calls.append(now)
            return True


chat_window = _Window()


def check_chat(provider: str) -> None:
    if provider == SIMULATOR:
        return
    cap = limit("COSTGUARD_MAX_CHATS_PER_MINUTE")
    if cap and not chat_window.admit(cap):
        raise _too_many("paid chat calls", cap, cap, "were made in the last minute")
