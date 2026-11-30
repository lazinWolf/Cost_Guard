from decimal import Context, Decimal, ROUND_HALF_UP

from .models import (
    DEFAULT_SUCCESS_THRESHOLD,
    OUTCOME_LIMIT_FIELDS,
    CaseCostComparison,
    ComparisonPolicy,
    ComparisonReport,
    ComparisonRequest,
    MetricComparison,
    ModelCostComparison,
    MonthlyProjection,
    OutcomeEconomics,
    OutcomeMetrics,
    PolicyResult,
    Workload,
)

MILLION = Decimal("1000000")
MONEY_PRECISION = Decimal("0.00000001")
METRIC_PRECISION = Decimal("0.0001")
PERCENT_PRECISION = Decimal("0.01")


# Wide enough that rounding never overflows for any bounded input (the default context has 28 digits).
_ROUNDING_CONTEXT = Context(prec=80)


def _round(value: Decimal, precision: Decimal) -> Decimal:
    return value.quantize(precision, rounding=ROUND_HALF_UP, context=_ROUNDING_CONTEXT)


def _compare(
    baseline: Decimal,
    candidate: Decimal,
    precision: Decimal,
) -> MetricComparison:
    delta = candidate - baseline
    if baseline == 0:
        delta_percent = Decimal("0") if candidate == 0 else None
    else:
        delta_percent = _round((delta / baseline) * 100, PERCENT_PRECISION)

    return MetricComparison(
        baseline=_round(baseline, precision),
        candidate=_round(candidate, precision),
        delta=_round(delta, precision),
        delta_percent=delta_percent,
    )


def _call_cost(call, prices) -> Decimal:
    price = prices[call.key]
    input_cost = Decimal(call.input_tokens) * price.input_per_million_usd / MILLION
    output_cost = Decimal(call.output_tokens) * price.output_per_million_usd / MILLION
    return input_cost + output_cost


def _workload_costs(workload: Workload, prices) -> dict[str, Decimal]:
    return {
        run.case_id: run.additional_charges_usd + sum(
            (_call_cost(call, prices) for call in run.calls),
            start=Decimal("0"),
        )
        for run in workload.runs
    }


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, start=Decimal("0")) / Decimal(len(values))


def _model_costs(workload: Workload, prices) -> dict[tuple[str, str], Decimal]:
    totals: dict[tuple[str, str], Decimal] = {}
    for run in workload.runs:
        for call in run.calls:
            totals[call.key] = totals.get(call.key, Decimal("0")) + _call_cost(
                call, prices
            )
    run_count = Decimal(len(workload.runs))
    return {key: total / run_count for key, total in totals.items()}


def _paired_quality(
    request: ComparisonRequest,
) -> tuple[MetricComparison | None, int]:
    baseline = {run.case_id: run for run in request.baseline.runs}
    candidate = {run.case_id: run for run in request.candidate.runs}
    paired = [
        (baseline[case_id].quality_score, candidate[case_id].quality_score)
        for case_id in sorted(baseline)
        if baseline[case_id].quality_score is not None
        and candidate[case_id].quality_score is not None
    ]
    if not paired:
        return None, 0
    return (
        _compare(
            _mean([baseline_score for baseline_score, _ in paired]),
            _mean([candidate_score for _, candidate_score in paired]),
            METRIC_PRECISION,
        ),
        len(paired),
    )


def _is_success(run, threshold: Decimal) -> bool:
    """A task succeeds when it completed and is unscored or scored at least `threshold`."""
    return run.status == "ok" and (run.quality_score is None or run.quality_score >= threshold)


def _calculate_workload_outcome(
    workload: Workload,
    costs: dict[str, Decimal],
    threshold: Decimal = DEFAULT_SUCCESS_THRESHOLD,
) -> OutcomeMetrics:
    total_tasks = len(workload.runs)
    total_cost = sum(costs.values(), Decimal("0"))
    successes = [_is_success(run, threshold) for run in workload.runs]
    successful_tasks = sum(successes)
    failed_tasks = total_tasks - successful_tasks
    unscored_tasks = sum(
        run.status == "ok" and run.quality_score is None for run in workload.runs
    )

    success_rate_percent = _round(
        Decimal(successful_tasks) / Decimal(total_tasks) * 100, PERCENT_PRECISION
    ) if total_tasks else Decimal("0.00")
    cost_per_task = _round(total_cost / Decimal(total_tasks), MONEY_PRECISION) if total_tasks else Decimal("0")
    cost_per_successful_task = (
        _round(total_cost / Decimal(successful_tasks), MONEY_PRECISION) if successful_tasks else None
    )

    wasted_spend = sum(
        (costs[run.case_id] for run, ok in zip(workload.runs, successes) if not ok), Decimal("0")
    )
    wasted_spend_usd = _round(wasted_spend, MONEY_PRECISION)
    wasted_spend_percent = (
        _round(wasted_spend / total_cost * 100, PERCENT_PRECISION) if total_cost > 0 else Decimal("0.00")
    )
    efficiency_score = (
        _round(Decimal("100") / cost_per_successful_task, METRIC_PRECISION)
        if cost_per_successful_task else Decimal("0.0000")
    )

    return OutcomeMetrics(
        total_tasks=total_tasks,
        successful_tasks=successful_tasks,
        failed_tasks=failed_tasks,
        unscored_tasks=unscored_tasks,
        success_rate_percent=success_rate_percent,
        cost_per_task_usd=cost_per_task,
        cost_per_successful_task_usd=cost_per_successful_task,
        wasted_spend_usd=wasted_spend_usd,
        wasted_spend_percent=wasted_spend_percent,
        efficiency_score=efficiency_score,
    )


def _calculate_outcome_economics(
    baseline: Workload,
    candidate: Workload,
    baseline_costs: dict[str, Decimal],
    candidate_costs: dict[str, Decimal],
    threshold: Decimal = DEFAULT_SUCCESS_THRESHOLD,
) -> OutcomeEconomics:
    base_out = _calculate_workload_outcome(baseline, baseline_costs, threshold)
    cand_out = _calculate_workload_outcome(candidate, candidate_costs, threshold)
    base_ecso = base_out.cost_per_successful_task_usd
    cand_ecso = cand_out.cost_per_successful_task_usd

    exact_base = _exact_outcome(baseline, baseline_costs, threshold)["ecso"]
    exact_cand = _exact_outcome(candidate, candidate_costs, threshold)["ecso"]
    cost_per_success_comp = (
        _compare(exact_base, exact_cand, MONEY_PRECISION)
        if exact_base is not None and exact_cand is not None else None
    )
    sr_comp = _compare(
        base_out.success_rate_percent,
        cand_out.success_rate_percent,
        PERCENT_PRECISION,
    )
    waste_comp = _compare(
        base_out.wasted_spend_usd,
        cand_out.wasted_spend_usd,
        MONEY_PRECISION,
    )

    marginal = None
    delta_success = cand_out.successful_tasks - base_out.successful_tasks
    delta_total_cost = sum(candidate_costs.values(), Decimal("0")) - sum(baseline_costs.values(), Decimal("0"))
    if delta_success > 0 and delta_total_cost > 0:
        marginal = _round(delta_total_cost / Decimal(delta_success), MONEY_PRECISION)

    if cand_ecso is None or base_ecso is None:
        side = "candidate" if cand_ecso is None else "baseline"
        summary = f"ECSO is undefined because the {side} produced no successful tasks."
    elif cand_ecso > base_ecso:
        summary = (
            f"Candidate unit economics regressed: Effective Cost per Successful Outcome (ECSO) increased by "
            f"{cost_per_success_comp.delta_percent}% to ${cand_ecso} / task "
            f"(Success Rate: {cand_out.success_rate_percent}% vs {base_out.success_rate_percent}%)."
        )
    elif cand_ecso < base_ecso:
        summary = (
            f"Candidate unit economics improved: Effective Cost per Successful Outcome (ECSO) decreased to "
            f"${cand_ecso} / task with {cand_out.success_rate_percent}% success rate."
        )
    else:
        summary = f"Unit economics parity: Both workloads deliver successful outcomes at ${cand_ecso} / task."
    unscored = base_out.unscored_tasks + cand_out.unscored_tasks
    if unscored:
        summary += f" {unscored} completed tasks have no comparable quality score and were counted as successes."

    return OutcomeEconomics(
        baseline=base_out,
        candidate=cand_out,
        cost_per_successful_task=cost_per_success_comp,
        success_rate=sr_comp,
        wasted_spend=waste_comp,
        marginal_cost_per_success_usd=marginal,
        summary=summary,
    )


def _exact_outcome(workload: Workload, costs: dict[str, Decimal], threshold: Decimal) -> dict:
    """Unrounded outcome figures: limits are checked against these, reports show rounded ones."""
    successes = [_is_success(run, threshold) for run in workload.runs]
    total = sum(costs.values(), Decimal("0"))
    wasted = sum((costs[run.case_id] for run, ok in zip(workload.runs, successes) if not ok), Decimal("0"))
    count = sum(successes)
    return {
        "ecso": total / count if count else None,
        "success_rate": Decimal(count) / len(successes) * 100 if successes else Decimal("0"),
        "wasted_percent": wasted / total * 100 if total > 0 else Decimal("0"),
    }


def _outcome_policy(
    policy: ComparisonPolicy, outcome: OutcomeEconomics, exact: tuple[dict, dict] | None = None,
) -> tuple[list[str], list[str]]:
    """Evaluate the ECSO, success-rate and wasted-spend limits."""
    base, cand = outcome.baseline, outcome.candidate
    if exact is None:
        exact = tuple({
            "ecso": side.cost_per_successful_task_usd,
            "success_rate": side.success_rate_percent,
            "wasted_percent": side.wasted_spend_percent,
        } for side in (base, cand))
    exact_base, exact_cand = exact
    unscored = base.unscored_tasks + cand.unscored_tasks
    if unscored and policy.unscored_tasks == "inconclusive":
        return [], [
            f"{unscored} completed tasks have no comparable quality score (missing or from a "
            "different evaluator), so outcome limits cannot be evaluated"
        ]

    violations: list[str] = []
    unknowns: list[str] = []
    if cand.cost_per_successful_task_usd is None:
        violations.append("candidate produced no successful tasks, so its ECSO is undefined")
    else:
        cap = policy.max_candidate_cost_per_successful_task_usd
        if cap is not None and exact_cand["ecso"] > cap:
            violations.append(
                f"candidate cost per successful task ${cand.cost_per_successful_task_usd} exceeds ${cap}"
            )
        tolerance = policy.max_ecso_increase_percent
        if tolerance is not None:
            if exact_base["ecso"] is None:
                unknowns.append("baseline produced no successful tasks, so the relative ECSO limit cannot be evaluated")
            elif exact_base["ecso"] == 0:
                if exact_cand["ecso"] > 0:
                    violations.append("ECSO increased from a zero-cost baseline")
            else:
                increase = (exact_cand["ecso"] / exact_base["ecso"] - 1) * 100
                if increase > tolerance:
                    violations.append(
                        f"ECSO increase {_round(increase, PERCENT_PRECISION)}% exceeds {tolerance}% "
                        f"(${base.cost_per_successful_task_usd} → ${cand.cost_per_successful_task_usd} per success)"
                    )

    minimum = policy.min_candidate_task_success_rate_percent
    if minimum is not None and exact_cand["success_rate"] < minimum:
        violations.append(
            f"candidate task success rate {cand.success_rate_percent}% is below required {minimum}%"
        )
    waste_cap = policy.max_candidate_wasted_spend_percent
    if waste_cap is not None and exact_cand["wasted_percent"] > waste_cap:
        violations.append(f"candidate wasted spend {cand.wasted_spend_percent}% exceeds {waste_cap}%")
    return violations, unknowns


def _policy_result(
    request: ComparisonRequest,
    baseline_cost: Decimal,
    candidate_cost: Decimal,
    quality: MetricComparison | None,
    outcome: OutcomeEconomics | None = None,
    exact_outcome: tuple[dict, dict] | None = None,
) -> PolicyResult:
    policy = request.policy
    if policy is None or not policy.has_limits():
        return PolicyResult(status="not_evaluated", violations=[])

    violations: list[str] = []
    unknowns: list[str] = []
    if policy.max_cost_increase_percent is not None:
        if baseline_cost == 0 and candidate_cost > 0:
            violations.append("cost increased from a zero-cost baseline")
        elif baseline_cost != 0:
            increase_percent = (
                (candidate_cost - baseline_cost) / baseline_cost
            ) * 100
            if increase_percent > policy.max_cost_increase_percent:
                displayed_increase = _round(increase_percent, PERCENT_PRECISION)
                violations.append(
                    f"cost increase {displayed_increase}% exceeds "
                    f"{policy.max_cost_increase_percent}%"
                )

    if (
        policy.max_candidate_cost_per_request_usd is not None
        and candidate_cost > policy.max_candidate_cost_per_request_usd
    ):
        displayed_cost = _round(candidate_cost, MONEY_PRECISION)
        violations.append(
            f"candidate cost ${displayed_cost} exceeds "
            f"${policy.max_candidate_cost_per_request_usd} per request"
        )

    if outcome is not None and any(getattr(policy, name) is not None for name in OUTCOME_LIMIT_FIELDS):
        violations_, unknowns_ = _outcome_policy(policy, outcome, exact_outcome)
        violations += violations_
        unknowns += unknowns_

    if any(getattr(policy, field) is not None for field in (
        "max_candidate_mean_latency_ms", "max_candidate_model_calls_per_case",
        "max_candidate_retries_per_case", "max_candidate_tool_steps_per_case",
        "max_candidate_agent_steps_per_case",
    )):
        unknowns.append("execution-behavior policies require versioned execution artifacts")
    if policy.max_monthly_cost_usd is not None:
        if request.monthly_requests is None:
            unknowns.append("monthly requests are required for the monthly cost policy")
        elif candidate_cost * request.monthly_requests > policy.max_monthly_cost_usd:
            violations.append("projected monthly cost exceeds the configured limit")
    if policy.min_candidate_quality_score is not None:
        if quality is None:
            unknowns.append("paired quality scores are required for the quality policy")
        elif quality.candidate < policy.min_candidate_quality_score:
            violations.append("candidate quality score is below the configured minimum")

    return PolicyResult(
        status="fail" if violations else "inconclusive" if unknowns else "pass",
        violations=violations,
        unknowns=unknowns,
    )


def compare_workloads(request: ComparisonRequest) -> ComparisonReport:
    prices = request.pricing.as_map()
    baseline_costs = _workload_costs(request.baseline, prices)
    candidate_costs = _workload_costs(request.candidate, prices)

    baseline_mean_cost = _mean(list(baseline_costs.values()))
    candidate_mean_cost = _mean(list(candidate_costs.values()))
    cost_comparison = _compare(
        baseline_mean_cost,
        candidate_mean_cost,
        MONEY_PRECISION,
    )

    baseline_latency = _mean([run.latency_ms for run in request.baseline.runs])
    candidate_latency = _mean([run.latency_ms for run in request.candidate.runs])

    baseline_models = _model_costs(request.baseline, prices)
    candidate_models = _model_costs(request.candidate, prices)
    model_costs = [
        ModelCostComparison(
            provider=provider,
            model=model,
            cost_per_request_usd=_compare(
                baseline_models.get((provider, model), Decimal("0")),
                candidate_models.get((provider, model), Decimal("0")),
                MONEY_PRECISION,
            ),
        )
        for provider, model in sorted(set(baseline_models) | set(candidate_models))
    ]
    model_costs.sort(
        key=lambda item: (
            -item.cost_per_request_usd.delta,
            item.provider,
            item.model,
        )
    )

    case_costs = [
        CaseCostComparison(
            case_id=case_id,
            cost_usd=_compare(
                baseline_costs[case_id],
                candidate_costs[case_id],
                MONEY_PRECISION,
            ),
        )
        for case_id in baseline_costs
    ]
    case_costs.sort(key=lambda item: (-item.cost_usd.delta, item.case_id))

    monthly_projection = None
    if request.monthly_requests is not None:
        monthly_projection = MonthlyProjection(
            requests=request.monthly_requests,
            cost_usd=_compare(
                baseline_mean_cost * request.monthly_requests,
                candidate_mean_cost * request.monthly_requests,
                MONEY_PRECISION,
            ),
        )

    quality, quality_cases_compared = _paired_quality(request)
    threshold = (
        request.policy.effective_success_threshold() if request.policy else DEFAULT_SUCCESS_THRESHOLD
    )
    outcome_economics = _calculate_outcome_economics(
        request.baseline, request.candidate, baseline_costs, candidate_costs, threshold
    )

    assumptions = [
        "Every workload case has equal weight.",
        "Costs use the supplied pricing catalog and observed token counts.",
        "Outcome economics evaluates effective cost per successful task (ECSO) and wasted spend.",
        f"A task succeeds when it completed and its quality score is at least {threshold}.",
    ]
    if quality is not None:
        assumptions.append(
            "Quality compares only cases scored in both baseline and candidate."
        )
    if request.monthly_requests is not None:
        assumptions.append(
            "Monthly projection assumes the compared workload mix is representative."
        )

    return ComparisonReport(
        baseline=request.baseline.name,
        candidate=request.candidate.name,
        cases_compared=len(request.baseline.runs),
        pricing_version=request.pricing.version,
        cost_per_request_usd=cost_comparison,
        mean_latency_ms=_compare(
            baseline_latency,
            candidate_latency,
            METRIC_PRECISION,
        ),
        quality_score=quality,
        quality_cases_compared=quality_cases_compared,
        case_costs=case_costs,
        model_costs=model_costs,
        monthly_projection=monthly_projection,
        policy=_policy_result(
            request, baseline_mean_cost, candidate_mean_cost, quality, outcome_economics,
            (_exact_outcome(request.baseline, baseline_costs, threshold),
             _exact_outcome(request.candidate, candidate_costs, threshold)),
        ),
        assumptions=assumptions,
        outcome_economics=outcome_economics,
    )
