"""Local and CI interface to the same persisted and stateless analysis engine."""

import argparse
import json
import sys
import time
from pathlib import Path

from . import db
from .economics import compare_artifacts
from .execution import ExecutionArtifact, ExperimentSpec
from .models import ComparisonPolicy, PricingCatalog


def _read(path: str):
    return json.loads(Path(path).read_text())


def _write(path: str | None, content: str):
    if path:
        Path(path).write_text(content)
    else:
        print(content)


def _evidence_notes(*artifacts) -> list[str]:
    if any(call.provider == "simulator" for artifact in artifacts
           for case in artifact.cases for call in case.calls):
        return ["Measured with CostGuard's offline simulator: token counts are exact for the "
                "text sent, prices are illustrative, no hosted model was called."]
    return []


def _markdown(report, notes: list[str] | None = None) -> str:
    lines = [f"# CostGuard comparison: {report.status}", ""]
    if notes:
        lines += [f"> {note}" for note in notes] + [""]
    if report.economic:
        cost = report.economic.cost_per_request_usd
        lines += [f"Cost/request: ${cost.baseline} → ${cost.candidate} ({cost.delta_percent}%)",
                  f"Mean latency: {report.economic.mean_latency_ms.baseline} → {report.economic.mean_latency_ms.candidate} ms",
                  f"Quality pairs: {report.economic.quality_cases_compared}"]
        monthly = report.economic.monthly_projection
        if monthly:
            lines.append(f"Monthly cost at {monthly.requests:,} requests: ${monthly.cost_usd.baseline} → "
                         f"${monthly.cost_usd.candidate}")
    out = report.outcome_economics
    if out:
        def ecso(value):
            return f"${value}" if value is not None else "undefined (no successes)"
        lines += [f"ECSO (cost per successful task): {ecso(out.baseline.cost_per_successful_task_usd)} → "
                  f"{ecso(out.candidate.cost_per_successful_task_usd)}"
                  + (f" ({out.cost_per_successful_task.delta_percent}%)" if out.cost_per_successful_task else ""),
                  f"Task success rate: {out.baseline.success_rate_percent}% → {out.candidate.success_rate_percent}%",
                  f"Wasted spend: {out.baseline.wasted_spend_percent}% → {out.candidate.wasted_spend_percent}%"]
    lines.append("")
    if report.contributors:
        lines += ["Largest observed increases:"] + [f"- {item}" for item in report.contributors]
    if report.reasons or report.policy.violations or report.policy.unknowns:
        lines += ["", "Evidence and policy:"] + [f"- {item}" for item in
            dict.fromkeys(report.reasons + report.policy.violations + report.policy.unknowns)]
    return "\n".join(lines) + "\n"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m costguard", description="CostGuard economic experiments")
    sub = p.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="Persist a versioned execution artifact")
    imp.add_argument("artifact")
    run = sub.add_parser("run", help="Queue an experiment")
    run.add_argument("spec")
    run.add_argument("--wait", action="store_true")
    run.add_argument("--timeout", type=float, default=900, help="seconds to wait with --wait (default 900)")
    execute = sub.add_parser("execute", help="Run an experiment spec here (no database) and write an artifact")
    execute.add_argument("spec")
    execute.add_argument("--output", required=True)
    verify = sub.add_parser("verify", help="Check that an artifact is a complete run of a spec")
    verify.add_argument("--spec", required=True)
    verify.add_argument("--artifact", required=True)
    baseline = sub.add_parser("baseline", help="Promote an existing artifact")
    baseline.add_argument("suite_id")
    baseline.add_argument("artifact_id")
    gate = sub.add_parser("gate", help="Compare artifacts and exit with a CI status")
    gate.add_argument("--baseline", required=True)
    gate.add_argument("--candidate", required=True)
    gate.add_argument("--pricing", required=True)
    gate.add_argument("--policy", required=True)
    gate.add_argument("--monthly-requests", type=int)
    gate.add_argument("--json-output")
    gate.add_argument("--markdown-output")
    measure = sub.add_parser("measure", help="Run the repository's RAG workload and write an artifact")
    measure.add_argument("--workload", default="costguard.workload.json")
    measure.add_argument("--name", default="workload")
    measure.add_argument("--pricing", help="pricing catalog (default: the illustrative simulator prices)")
    measure.add_argument("--output", required=True)
    report = sub.add_parser("report", help="Export a saved comparison report")
    report.add_argument("report_id")
    report.add_argument("--json-output")
    scenario = sub.add_parser("scenario", help="Reprice a saved artifact")
    scenario.add_argument("artifact_id")
    scenario.add_argument("--pricing", required=True)
    scenario.add_argument("--monthly-requests", type=int, required=True)
    return p


def main(argv=None) -> int:
    from .config import load_env
    load_env()
    args = parser().parse_args(argv)
    try:
        if args.command == "import":
            artifact = ExecutionArtifact.model_validate(_read(args.artifact))
            artifact_id, created = db.import_artifact(artifact)
            print(json.dumps({"artifact_id": artifact_id, "created": created}))
        elif args.command == "run":
            spec = ExperimentSpec.model_validate(_read(args.spec))
            from .providers import NAMES
            if spec.provider not in NAMES:
                raise ValueError(f"unknown provider {spec.provider!r}; choose one of {sorted(NAMES)}")
            job_id = db.create_job(spec)
            print(json.dumps({"job_id": job_id}), flush=True)
            if args.wait:
                started, hinted = time.monotonic(), False
                while True:
                    job = db.get_job(job_id)
                    if job is None:
                        raise ValueError(f"job {job_id} disappeared")
                    if job["state"] not in {"queued", "running"}:
                        print(json.dumps(job), flush=True)
                        return 0 if job["state"] == "completed" else 2
                    waited = time.monotonic() - started
                    if job["state"] == "queued" and waited > 30 and not hinted:
                        print("CostGuard: job still queued after 30s; is a runner up? "
                              "(python -m costguard.runner)", file=sys.stderr, flush=True)
                        hinted = True
                    if waited > args.timeout:
                        raise TimeoutError(f"job {job_id} still {job['state']} after {args.timeout:g}s; "
                                           "it stays queued and can be checked later")
                    time.sleep(1)
        elif args.command == "execute":
            from .runner import execute_spec
            spec = ExperimentSpec.model_validate(_read(args.spec))
            artifact = execute_spec(spec)
            _write(args.output, artifact.model_dump_json(indent=2))
            failed = sum(case.status != "ok" for case in artifact.cases)
            print(json.dumps({"cases": len(artifact.cases), "failed": failed, "output": args.output}))
            return 0 if failed == 0 and len(artifact.cases) == len(spec.cases) else 2
        elif args.command == "verify":
            from .runner import spec_mismatches
            reasons = spec_mismatches(ExperimentSpec.model_validate(_read(args.spec)),
                                      ExecutionArtifact.model_validate(_read(args.artifact)))
            print(json.dumps({"matches": not reasons, "reasons": reasons}))
            return 0 if not reasons else 2
        elif args.command == "baseline":
            db.set_baseline(args.suite_id, args.artifact_id)
            print(json.dumps({"suite_id": args.suite_id, "artifact_id": args.artifact_id}))
        elif args.command == "gate":
            left = ExecutionArtifact.model_validate(_read(args.baseline))
            right = ExecutionArtifact.model_validate(_read(args.candidate))
            pricing = PricingCatalog.model_validate(_read(args.pricing))
            policy = ComparisonPolicy.model_validate(_read(args.policy))
            if not policy.has_limits():
                raise ValueError("gate requires at least one policy threshold")
            report = compare_artifacts(left, right, pricing, policy, args.monthly_requests)
            print(f"CostGuard gate: {report.status}", file=sys.stderr)
            payload = report.model_dump_json(indent=2)
            _write(args.json_output, payload)
            if args.markdown_output:
                _write(args.markdown_output, _markdown(report, _evidence_notes(left, right)))
            return 0 if report.status == "pass" else 1 if report.status == "fail" else 2
        elif args.command == "measure":
            from .rag_qa import RAG_PRICING, measure_workload
            pricing = PricingCatalog.model_validate(_read(args.pricing)) if args.pricing else RAG_PRICING
            artifact = measure_workload(_read(args.workload), name=args.name, pricing=pricing)
            _write(args.output, artifact.model_dump_json(indent=2))
            print(json.dumps({"cases": len(artifact.cases), "output": args.output}))
        elif args.command == "report":
            result = db.get_comparison(args.report_id)
            if result is None:
                raise ValueError("report not found")
            _write(args.json_output, json.dumps(result, indent=2))
        elif args.command == "scenario":
            from .api import scenario, ScenarioInput
            outcome = scenario(ScenarioInput(artifact_id=args.artifact_id,
                pricing=PricingCatalog.model_validate(_read(args.pricing)),
                monthly_requests=args.monthly_requests))
            print(json.dumps(outcome, default=lambda value: value.model_dump(mode="json")))
            if outcome["status"] == "inconclusive":
                return 2
    except Exception as exc:
        print(f"CostGuard: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
