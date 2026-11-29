"""
CostGuard RAG demonstration: grounded Q&A, tracing, and a measured retrieval-depth gate.

1. Ask the RAG bot two questions (retrieval + LLM call, traced).
2. Show the tracer's aggregate telemetry.
3. Run the same 6-question suite at top_k=2 and top_k=8, record both as execution
   artifacts and gate the change on ECSO. All figures below are measured in this run.

Offline, the "model" is CostGuard's labelled simulator with illustrative prices. Set a
provider key or GATEWAY_URL (and pass matching pricing) to measure a real model.
"""

from costguard.observability import tracer
from costguard.rag_qa import CostGuardRAGBot, profile_rag_devops_workload


def fmt(value, spec=".8f"):
    return "n/a" if value is None else format(value, spec)


def main():
    print("=" * 76)
    print("  CostGuard: RAG Q&A, tracing and a measured ECSO gate")
    print("=" * 76)

    print("\n[1] RAG Q&A")
    bot = CostGuardRAGBot()
    for question in ("How does CostGuard gate economic regressions in CI/CD pipelines?",
                     "What are the valid step kinds in execution traces?"):
        res = bot.ask(question, top_k=2)
        t = res["llm_telemetry"]
        label = " (simulated)" if t["simulated"] else ""
        print(f"\n  Q: {question}")
        print(f"     retrieved {res['retrieved_chunks']} chunks (~{res['retrieved_tokens']} tokens) "
              f"from {', '.join(res['sources'])}")
        print(f"     model {t['provider']}/{t['model']}{label}: {t['prompt_tokens']} in / "
              f"{t['completion_tokens']} out tokens, {t['latency_ms']} ms, TTFT {t['ttft_ms'] or 'n/a (not streamed)'}")
        print(f"     answer: {res['answer']}")

    print("\n[2] Tracer telemetry")
    m = tracer.get_metrics()
    print(f"  traces {m['total_traces']} | p95 {m['p95_latency_ms']} ms | mean {m['mean_latency_ms']} ms | "
          f"simulated LLM calls {m['simulated_llm_calls']} | spans {m['spans_by_kind']}")

    print("\n[3] Retrieval depth change: top_k=2 (baseline) -> top_k=8 (candidate)")
    profile = profile_rag_devops_workload()
    report, base, cand = profile["report"], profile["baseline"], profile["candidate"]
    e, out = report.economic, report.outcome_economics
    tokens = [sum(c.calls[0].input_tokens for c in a.cases) / len(a.cases) for a in (base, cand)]
    print(f"  cases per side           {len(base.cases)} (evaluator: retrieval-hit:v1)")
    print(f"  mean input tokens        {tokens[0]:.0f} -> {tokens[1]:.0f}")
    if e:
        print(f"  cost per request         ${fmt(e.cost_per_request_usd.baseline)} -> "
              f"${fmt(e.cost_per_request_usd.candidate)} ({e.cost_per_request_usd.delta_percent}%)")
    if out:
        print(f"  task success rate        {out.baseline.success_rate_percent}% -> {out.candidate.success_rate_percent}%")
        print(f"  ECSO (cost per success)  ${fmt(out.baseline.cost_per_successful_task_usd)} -> "
              f"${fmt(out.candidate.cost_per_successful_task_usd)}")
        print(f"  summary                  {out.summary}")
    print(f"\n  GATE: {report.status.upper()} (CLI exit code "
          f"{ {'pass': 0, 'fail': 1}.get(report.status, 2) })")
    for item in report.policy.violations + report.policy.unknowns + report.reasons:
        print(f"   - {item}")
    print("=" * 76)


if __name__ == "__main__":
    main()
