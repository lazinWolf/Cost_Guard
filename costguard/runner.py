"""Sequential experiment runner. Network calls are never replayed after a lost lease."""

import json
import socket
import threading
import time
from decimal import Decimal
from typing import Literal
from uuid import uuid4

import httpx

from . import db
from .economics import case_cost
from .execution import Call, CaseExecution, CaseInput, ExecutionArtifact, ExperimentSpec, Step
from .gateway import chat_target, gateway_headers, open_client, usage_source, usage_tokens
from .investigation_worker import execute_investigation


def _quality(answer: str, case: CaseInput) -> tuple[Decimal | None, str | None]:
    if case.expected_facts is not None:
        text = answer.casefold()
        hits = sum(1 for spellings in case.expected_facts if any(s.casefold() in text for s in spellings))
        return (Decimal(hits) / Decimal(len(case.expected_facts))).quantize(Decimal("0.0001")), "facts:v1"
    if case.expected_text is None:
        return None, None
    passed = answer.strip().casefold() == case.expected_text.strip().casefold()
    return Decimal("1") if passed else Decimal("0"), "exact:v1"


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
                try:
                    path, model_id = chat_target(spec.provider, spec.model)
                    response = client.post(
                        path,
                        json={"model": model_id,
                              "messages": [{"role": "system", "content": spec.system_prompt},
                                           {"role": "user", "content": text}],
                              "max_tokens": spec.limits.max_output_tokens,
                              "stream": False},
                        timeout=spec.limits.timeout_seconds,
                    )
                    response.raise_for_status()
                    data = response.json()
                    answer = data["choices"][0]["message"]["content"] or ""
                    input_tokens, output_tokens = usage_tokens(spec.provider, data.get("usage"))
                    if input_tokens is not None and output_tokens is not None:
                        call_usage = usage_source(spec.provider)
                    else:
                        input_tokens = output_tokens = None
                    call_status = "ok"
                    error = None
                except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
                    error = f"model request failed: {type(exc).__name__}"
                elapsed = Decimal(str(round((time.monotonic() - call_started) * 1000, 4)))
                calls.append(Call(
                    call_id=str(uuid4()), step_id=model_step, provider=spec.provider,
                    model=spec.model, input_tokens=input_tokens,
                    output_tokens=output_tokens, usage_source=call_usage,
                    status=call_status, latency_ms=elapsed, attempt=attempt,
                ))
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


def _artifact(spec: ExperimentSpec, cases: list[CaseExecution]) -> ExecutionArtifact:
    return ExecutionArtifact(
        artifact_id=uuid4(), suite_id=spec.suite_id, name=spec.name,
        configuration={"kind": spec.kind, "provider": spec.provider,
                       "model": spec.model, "system_prompt": spec.system_prompt,
                       "limits": spec.limits.model_dump_json()},
        pricing=spec.pricing, cases=cases,
    )


def execute_spec(spec: ExperimentSpec) -> ExecutionArtifact:
    """Run every case of `spec` here, without the database or queue (the `execute` CLI).

    Same calls, scoring and spend threshold as a queued job; the artifact is returned, not saved.
    """
    cases: list[CaseExecution] = []
    spent = Decimal("0")
    with open_client(spec.provider) as client:
        for input_case in spec.cases:
            if spec.limits.stop_after_usd is not None and spent >= spec.limits.stop_after_usd:
                break
            case = run_case(spec, input_case, client)
            cases.append(case)
            amount = case_cost(case, spec.pricing)
            if amount is None and spec.limits.stop_after_usd is not None:
                break
            spent += amount or Decimal("0")
    return _artifact(spec, cases)


def execute_job(job_id: str, spec: ExperimentSpec, gateway_url: str | None = None) -> str:
    cases: list[CaseExecution] = []
    spent = Decimal("0")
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
        # Vertex is called directly with Workload Identity; other providers go through the gateway.
        with (httpx.Client(base_url=gateway_url, headers=gateway_headers()) if gateway_url
              else open_client(spec.provider)) as client:
            for input_case in spec.cases:
                job = db.get_job(job_id)
                if job is None or job["state"] == "cancelled":
                    break
                if spec.limits.stop_after_usd is not None and spent >= spec.limits.stop_after_usd:
                    db.update_job(job_id, state="interrupted", error="configured spend threshold reached")
                    break
                db.update_job(job_id, progress=len(cases))
                case = run_case(spec, input_case, client,
                                should_continue=lambda: (db.get_job(job_id) or {}).get("state") == "running")
                cases.append(case)
                amount = case_cost(case, spec.pricing)
                if amount is not None:
                    spent += amount
                db.update_job(job_id, progress=len(cases))
                if amount is None and spec.limits.stop_after_usd is not None:
                    db.update_job(job_id, state="interrupted",
                                  error="spend threshold cannot be enforced without usage")
                    break
                if case.status == "cancelled":
                    break
    finally:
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
