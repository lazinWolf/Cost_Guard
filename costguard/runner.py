"""Sequential experiment runner. Network calls are never replayed after a lost lease."""

import hashlib
import json
import socket
import threading
import time
from decimal import Decimal
from typing import Literal
from uuid import uuid4

import httpx

from . import db, providers
from .economics import case_cost
from .execution import Call, CaseExecution, CaseInput, ExecutionArtifact, ExperimentSpec, Step
from .investigation_worker import execute_investigation
from .observability import tracer


def _quality(answer: str, case: CaseInput) -> tuple[Decimal | None, str | None]:
    if case.expected_facts is not None:
        text = answer.casefold()
        hits = sum(1 for spellings in case.expected_facts if any(s.casefold() in text for s in spellings))
        return (Decimal(hits) / Decimal(len(case.expected_facts))).quantize(Decimal("0.0001")), "facts:v1"
    if case.expected_text is None:
        return None, None
    passed = answer.strip().casefold() == case.expected_text.strip().casefold()
    return Decimal("1") if passed else Decimal("0"), "exact:v1"


OUTPUT_TAG_CHARS = 2000  # answers are kept for review and the investigator, bounded per call


def _record_call_span(span, spec: ExperimentSpec, call: Call, error: str | None) -> None:
    """Trace attributes for one model call, named as LLMClient names them (Traces page, Jaeger)."""
    entry = next((e for e in spec.pricing.entries if e.provider == call.provider and e.model == call.model), None)
    cost = (float((Decimal(call.input_tokens) * entry.input_per_million_usd
                   + Decimal(call.output_tokens) * entry.output_per_million_usd) / Decimal(1_000_000))
            if entry and call.input_tokens is not None and call.output_tokens is not None else None)
    attributes = {"simulated": call.provider == "simulator", "usage_source": call.usage_source,
                  "prompt_tokens": call.input_tokens, "completion_tokens": call.output_tokens,
                  "cost_usd": cost, "finish_reason": call.tags.get("finish_reason"),
                  "truncated": call.tags.get("finish_reason") == "length", "suite_id": spec.suite_id,
                  "run": spec.name}
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, value)
    if call.status != "ok":
        span.status = "error"
        span.set_attribute("error", error or "model call failed")


def run_case(spec: ExperimentSpec, case: CaseInput, client: httpx.Client,
             should_continue=lambda: True) -> CaseExecution:
    started = time.monotonic()
    calls: list[Call] = []
    steps: list[Step] = []
    answer = ""
    error = None
    if spec.kind == "tool_loop":
        if spec.limits.max_tool_calls < 1 or spec.limits.max_steps < 2:
            error = "tool or step limit prevents this workload"
        else:
            steps.append(Step(step_id="tool-1", kind="tool", name="word_count",
                              latency_ms=Decimal("0"), tags={"words": str(len(case.prompt.split()))}))
    if error is None:
        text = case.prompt
        if spec.kind == "tool_loop":
            text += f"\nWord count: {len(case.prompt.split())}"
        if not should_continue():
            error = "cancelled"
        else:
            model_step = "model-1"
            steps.append(Step(step_id=model_step, kind="model", name=spec.model, latency_ms=Decimal("0")))
            for attempt in range(1, spec.limits.max_attempts + 1):
                if not should_continue():
                    error = "cancelled"
                    break
                call_started = time.monotonic()
                call_usage: Literal["provider", "gateway", "missing"] = "missing"
                input_tokens: int | None = None
                output_tokens: int | None = None
                call_status: Literal["ok", "error"] = "error"
                tags: dict[str, str] = {}
                with tracer.start_span(f"llm:{spec.provider}:{spec.model}", kind="llm",
                                       attributes={"provider": spec.provider, "model": spec.model,
                                                   "case_id": case.case_id, "attempt": attempt,
                                                   "max_tokens": spec.limits.max_output_tokens}) as span:
                    try:
                        response = providers.post_chat(client, spec.provider, {
                            "model": providers.model_id(spec.provider, spec.model),
                            "messages": [{"role": "system", "content": spec.system_prompt},
                                         {"role": "user", "content": text}],
                            "max_tokens": spec.limits.max_output_tokens,
                            "stream": False,
                        }, timeout=spec.limits.timeout_seconds)
                        response.raise_for_status()
                        data = response.json()
                        # Usage first: a reply without an answer (all output tokens spent on
                        # reasoning) is still billed, so its tokens must be recorded.
                        input_tokens, output_tokens = providers.usage_tokens(spec.provider, data.get("usage"))
                        if input_tokens is not None and output_tokens is not None:
                            call_usage = providers.usage_source(spec.provider)
                        else:
                            input_tokens = output_tokens = None
                        choice = data["choices"][0]
                        answer = (choice.get("message") or {}).get("content") or ""
                        tags["output"] = answer[:OUTPUT_TAG_CHARS]
                        if len(answer) > OUTPUT_TAG_CHARS:
                            tags["output_clipped"] = "true"
                        if isinstance(choice.get("finish_reason"), str):
                            # "length" means max_output_tokens cut the answer off (possibly before
                            # any text: reasoning models spend output tokens on thinking first).
                            tags["finish_reason"] = choice["finish_reason"]
                        call_status = "ok"
                        error = None
                    except httpx.HTTPStatusError as exc:
                        error = f"model request failed: HTTP {exc.response.status_code}"
                    except httpx.TimeoutException:
                        error = f"model request failed: no reply within {spec.limits.timeout_seconds} s"
                    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                        error = f"model request failed: {type(exc).__name__}"
                    if error:
                        tags["error"] = error[:200]
                    elapsed = Decimal(str(round((time.monotonic() - call_started) * 1000, 4)))
                    calls.append(Call(
                        call_id=str(uuid4()), step_id=model_step, provider=spec.provider,
                        model=spec.model, input_tokens=input_tokens,
                        output_tokens=output_tokens, usage_source=call_usage,
                        status=call_status, latency_ms=elapsed, attempt=attempt, tags=tags,
                    ))
                    _record_call_span(span, spec, calls[-1], error)
                if call_status == "ok":
                    break
            steps[-1].latency_ms = sum((call.latency_ms for call in calls), Decimal("0"))
            steps[-1].status = "ok" if error is None else "error"
    quality, evaluator = _quality(answer, case) if error is None else (None, None)
    status: Literal["ok", "error", "cancelled"] = (
        "cancelled" if error == "cancelled" else "error" if error else "ok")
    return CaseExecution(
        case_id=case.case_id, status=status,
        latency_ms=Decimal(str(round((time.monotonic() - started) * 1000, 4))),
        calls=calls, steps=steps, quality_score=quality, evaluator=evaluator,
        error=error,
    )


def cases_fingerprint(spec: ExperimentSpec) -> str:
    """SHA-256 of the case prompts and scoring rules, recorded so a run can be tied to its spec."""
    payload = json.dumps([case.model_dump(mode="json") for case in spec.cases], sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _configuration(spec: ExperimentSpec) -> dict[str, str]:
    return {"kind": spec.kind, "provider": spec.provider, "model": spec.model,
            "system_prompt": spec.system_prompt, "limits": spec.limits.model_dump_json(),
            "cases_sha256": cases_fingerprint(spec)}


def spec_mismatches(spec: ExperimentSpec, artifact: ExecutionArtifact) -> list[str]:
    """Why `artifact` is not a complete run of `spec` (empty when it is).

    Used by the PR gate to accept a recorded run only for the configuration it claims to measure.
    """
    reasons = []
    if artifact.suite_id != spec.suite_id:
        reasons.append(f"suite {artifact.suite_id!r} is not the spec's {spec.suite_id!r}")
    recorded, expected = artifact.configuration, _configuration(spec)
    for key in ("kind", "provider", "model", "system_prompt", "cases_sha256"):
        if key not in recorded:
            reasons.append(f"the run does not record {key}; measure it again")
        elif recorded[key] != expected[key]:
            reasons.append(f"{key} differs from the spec")
    if "limits" in recorded:
        then, now = json.loads(recorded["limits"]), json.loads(expected["limits"])
        reasons += [f"limit {key} differs from the spec" for key in sorted(then.keys() & now.keys())
                    if then[key] != now[key]]
    ran = [case.case_id for case in artifact.cases]
    if ran != [case.case_id for case in spec.cases]:
        reasons.append("the run's cases are not the spec's cases")
    failed = [case.case_id for case in artifact.cases if case.status != "ok"]
    if failed:
        reasons.append(f"cases failed: {', '.join(failed)}")
    return reasons


class _RunTrace:
    """One trace per run: a root span for the run and one span per case (model calls nest inside)."""

    def __init__(self, spec: ExperimentSpec, job_id: str | None = None):
        self.spec, self.job_id = spec, job_id

    def __enter__(self):
        spec = self.spec
        self._trace = tracer.start_trace(f"run {spec.name}", metadata={
            "suite_id": spec.suite_id, "run": spec.name, "model": f"{spec.provider}/{spec.model}",
            **({"job_id": self.job_id} if self.job_id else {})})
        self._trace.__enter__()
        self._root = tracer.start_span(f"run {spec.name}", kind="workflow", attributes={
            "suite_id": spec.suite_id, "provider": spec.provider, "model": spec.model,
            "cases": len(spec.cases), **({"job_id": self.job_id} if self.job_id else {})})
        self._root.__enter__()
        return self

    def case(self, case: CaseInput, run):
        with tracer.start_span(f"case {case.case_id}", kind="workflow", attributes={"case_id": case.case_id}) as span:
            result = run()
            span.set_attribute("case_status", result.status)
            if result.quality_score is not None:
                span.set_attribute("quality_score", float(result.quality_score))
            if result.status == "error":
                span.status = "error"
            return result

    def __exit__(self, *exc):
        self._root.__exit__(*exc)
        self._trace.__exit__(*exc)
        return False


def _artifact(spec: ExperimentSpec, cases: list[CaseExecution]) -> ExecutionArtifact:
    return ExecutionArtifact(
        artifact_id=uuid4(), suite_id=spec.suite_id, name=spec.name,
        configuration=_configuration(spec), pricing=spec.pricing, cases=cases,
    )


def execute_spec(spec: ExperimentSpec) -> ExecutionArtifact:
    """Run every case of `spec` here, without the database or queue (the `execute` CLI).

    Same calls, scoring and spend threshold as a queued job; the artifact is returned, not saved.
    """
    cases: list[CaseExecution] = []
    spent = Decimal("0")
    with providers.open_client(spec.provider) as client, _RunTrace(spec) as trace:
        for input_case in spec.cases:
            if spec.limits.stop_after_usd is not None and spent >= spec.limits.stop_after_usd:
                break
            case = trace.case(input_case, lambda: run_case(spec, input_case, client))
            cases.append(case)
            amount = case_cost(case, spec.pricing)
            if amount is None and spec.limits.stop_after_usd is not None:
                break
            spent += amount or Decimal("0")
    return _artifact(spec, cases)


LIVE_ANSWER_CHARS = 600
SUCCESS_SCORE = Decimal("0.70")  # ComparisonPolicy's default success threshold


def _live_entry(case: CaseExecution, prompt: str, pricing) -> dict:
    """One answered question as the job page shows it while the run is still going."""
    call = case.calls[-1] if case.calls else None
    answer = (call.tags.get("output", "") if call else "")[:LIVE_ANSWER_CHARS]
    cost = case_cost(case, pricing)
    return {"case_id": case.case_id, "prompt": prompt[:300], "status": case.status, "answer": answer,
            "finish_reason": call.tags.get("finish_reason") if call else None,
            "score": case.quality_score,
            "correct": None if case.quality_score is None else case.quality_score >= SUCCESS_SCORE,
            "input_tokens": call.input_tokens if call else None, "output_tokens": call.output_tokens if call else None,
            "cost_usd": cost, "latency_ms": case.latency_ms, "attempts": len(case.calls),
            "error": call.tags.get("error") if call else None}


def execute_job(job_id: str, spec: ExperimentSpec) -> str:
    try:
        client = providers.open_client(spec.provider)
    except providers.ProviderError as exc:  # names a missing setting, never a secret
        db.update_job(job_id, state="failed", error=f"Provider unavailable: {exc}")
        return job_id
    cases: list[CaseExecution] = []
    spent = Decimal("0")
    live: dict = {"current": None, "done": [], "spent_usd": "0", "spend_known": True}
    heartbeat_stop = threading.Event()

    def heartbeat():
        while not heartbeat_stop.wait(15):
            try:
                if (db.get_job(job_id) or {}).get("state") != "running":
                    break
                db.update_job(job_id)
            except Exception as exc:  # a database blip must not silently end the lease renewal
                print(json.dumps({"event": "heartbeat_error", "job_id": job_id, "type": type(exc).__name__}), flush=True)

    heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
    heartbeat_thread.start()
    try:
        with client, _RunTrace(spec, job_id) as trace:
            for input_case in spec.cases:
                job = db.get_job(job_id)
                if job is None or job["state"] == "cancelled":
                    break
                if spec.limits.stop_after_usd is not None and spent >= spec.limits.stop_after_usd:
                    db.update_job(job_id, state="interrupted", error="configured spend threshold reached")
                    break
                live["current"] = {"case_id": input_case.case_id, "prompt": input_case.prompt[:300],
                                   "index": len(cases) + 1, "started_at": time.time()}
                db.update_job(job_id, progress=len(cases), live=live)
                case = trace.case(input_case, lambda: run_case(
                    spec, input_case, client,
                    should_continue=lambda: (db.get_job(job_id) or {}).get("state") == "running"))
                cases.append(case)
                amount = case_cost(case, spec.pricing)
                if amount is not None:
                    spent += amount
                else:
                    live["spend_known"] = False
                live.update(current=None, spent_usd=str(spent))
                live["done"].append(_live_entry(case, input_case.prompt, spec.pricing))
                db.update_job(job_id, progress=len(cases), live=live)
                if amount is None and spec.limits.stop_after_usd is not None:
                    db.update_job(job_id, state="interrupted",
                                  error="spend threshold cannot be enforced without usage")
                    break
                if case.status == "cancelled":
                    break
    finally:
        if live["current"] is not None:  # stopped mid-question (cancelled or an error)
            live["current"] = None
            try:
                db.update_job(job_id, live=live)
            except Exception:
                pass
        heartbeat_stop.set()
        heartbeat_thread.join(timeout=1)
    if not cases:
        job = db.get_job(job_id)
        if job and job["state"] == "running":
            db.update_job(job_id, state="failed", error="no cases completed")
        return job_id
    artifact_id, _ = db.import_artifact(_artifact(spec, cases))
    job = db.get_job(job_id)
    if job and job["state"] == "running":
        db.update_job(job_id, state="completed" if len(cases) == len(spec.cases) else "interrupted",
                      progress=len(cases), artifact_id=artifact_id)
    elif job:
        db.update_job(job_id, progress=len(cases), artifact_id=artifact_id)
    return job_id


def _log(event: str, **fields) -> None:
    print(json.dumps({"event": event, "runner": socket.gethostname(), **fields}), flush=True)


def work_forever() -> None:
    from .observability import PROCESS
    PROCESS["name"] = "runner"
    while True:
        try:
            claimed = db.claim_job()
            if claimed:
                job_id, spec = claimed
                _log("job_started", job_id=job_id, cases=len(spec.cases))
                started = time.monotonic()
                try:
                    execute_job(job_id, spec)
                except Exception as exc:
                    db.update_job(job_id, state="failed", error=f"runner error: {type(exc).__name__}")
                job = db.get_job(job_id) or {}
                _log("job_finished", job_id=job_id, state=job.get("state"),
                     seconds=round(time.monotonic() - started, 2))
                continue
            investigation_id = db.claim_investigation()
            if investigation_id:
                _log("investigation_started", investigation_id=investigation_id)
                execute_investigation(investigation_id)
                _log("investigation_finished", investigation_id=investigation_id)
                continue
        except Exception as exc:
            print(json.dumps({"event": "runner_error", "type": type(exc).__name__}), flush=True)
        time.sleep(1)


if __name__ == "__main__":
    work_forever()
