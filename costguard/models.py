from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Schema(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_encoders={Decimal: float},
    )


class ModelPrice(Schema):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    input_per_million_usd: Decimal = Field(ge=0, le=1_000_000)
    output_per_million_usd: Decimal = Field(ge=0, le=1_000_000)

    @property
    def key(self) -> tuple[str, str]:
        return self.provider, self.model


class PricingCatalog(Schema):
    version: str = Field(min_length=1)
    source: str | None = None
    entries: list[ModelPrice] = Field(min_length=1)

    @model_validator(mode="after")
    def prices_are_unique(self) -> "PricingCatalog":
        keys = [entry.key for entry in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("pricing entries must be unique by provider and model")
        return self

    def as_map(self) -> dict[tuple[str, str], ModelPrice]:
        return {entry.key: entry for entry in self.entries}


class ModelCall(Schema):
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    input_tokens: int = Field(ge=0, le=10**12, strict=True)
    output_tokens: int = Field(ge=0, le=10**12, strict=True)

    @property
    def key(self) -> tuple[str, str]:
        return self.provider, self.model


class WorkloadRun(Schema):
    case_id: str = Field(min_length=1)
    calls: list[ModelCall] = Field(min_length=1)
    latency_ms: Decimal = Field(ge=0)
    quality_score: Decimal | None = Field(default=None, ge=0, le=1)
    additional_charges_usd: Decimal = Field(default=Decimal("0"), ge=0)
    status: Literal["ok", "error", "cancelled"] = Field(default="ok")


class Workload(Schema):
    name: str = Field(min_length=1)
    runs: list[WorkloadRun] = Field(min_length=1)

    @model_validator(mode="after")
    def case_ids_are_unique(self) -> "Workload":
        case_ids = [run.case_id for run in self.runs]
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("case_id values must be unique within a workload")
        return self


class ComparisonPolicy(Schema):
    max_cost_increase_percent: Decimal | None = Field(default=None, ge=0)
    max_candidate_cost_per_request_usd: Decimal | None = Field(default=None, ge=0)
    max_monthly_cost_usd: Decimal | None = Field(default=None, ge=0)
    min_candidate_quality_score: Decimal | None = Field(default=None, ge=0, le=1)
    max_candidate_mean_latency_ms: Decimal | None = Field(default=None, ge=0)
    max_candidate_model_calls_per_case: Decimal | None = Field(default=None, ge=0)
    max_candidate_retries_per_case: Decimal | None = Field(default=None, ge=0)
    max_candidate_tool_steps_per_case: Decimal | None = Field(default=None, ge=0)
    max_candidate_agent_steps_per_case: Decimal | None = Field(default=None, ge=0)
    max_candidate_cost_per_successful_task_usd: Decimal | None = Field(default=None, ge=0)
    min_candidate_task_success_rate_percent: Decimal | None = Field(default=None, ge=0, le=100)
    max_candidate_wasted_spend_percent: Decimal | None = Field(default=None, ge=0, le=100)
    # Relative ECSO gate: fail when candidate ECSO exceeds baseline ECSO by more than this
    # percentage (a 1.2x tolerance is 20).
    max_ecso_increase_percent: Decimal | None = Field(default=None, ge=0)
    # Outcome settings (not limits). A task succeeds when it completed and its quality score
    # is at least success_threshold (default 0.70). Unscored tasks make outcome limits unknown
    # unless unscored_tasks is "success".
    success_threshold: Decimal | None = Field(default=None, ge=0, le=1)
    unscored_tasks: Literal["inconclusive", "success"] = "inconclusive"

    def has_limits(self) -> bool:
        return any(getattr(self, name) is not None for name in POLICY_LIMIT_FIELDS)

    def effective_success_threshold(self) -> Decimal:
        return self.success_threshold if self.success_threshold is not None else DEFAULT_SUCCESS_THRESHOLD


DEFAULT_SUCCESS_THRESHOLD = Decimal("0.70")
OUTCOME_LIMIT_FIELDS = (
    "max_candidate_cost_per_successful_task_usd",
    "max_ecso_increase_percent",
    "min_candidate_task_success_rate_percent",
    "max_candidate_wasted_spend_percent",
)
POLICY_LIMIT_FIELDS = tuple(
    name for name in ComparisonPolicy.model_fields
    if name not in {"success_threshold", "unscored_tasks"}
)


class ComparisonRequest(Schema):
    baseline: Workload
    candidate: Workload
    pricing: PricingCatalog
    monthly_requests: int | None = Field(default=None, ge=0, le=10**12, strict=True)
    policy: ComparisonPolicy | None = None

    @model_validator(mode="after")
    def inputs_are_comparable(self) -> "ComparisonRequest":
        baseline_ids = {run.case_id for run in self.baseline.runs}
        candidate_ids = {run.case_id for run in self.candidate.runs}
        if baseline_ids != candidate_ids:
            missing = sorted(baseline_ids - candidate_ids)
            added = sorted(candidate_ids - baseline_ids)
            raise ValueError(
                f"baseline and candidate case_id values must match; "
                f"missing={missing}, added={added}"
            )

        known_prices = set(self.pricing.as_map())
        used_models = {
            call.key
            for workload in (self.baseline, self.candidate)
            for run in workload.runs
            for call in run.calls
        }
        unknown = sorted(used_models - known_prices)
        if unknown:
            names = [f"{provider}/{model}" for provider, model in unknown]
            raise ValueError(f"pricing is missing for: {', '.join(names)}")
        return self


class MetricComparison(Schema):
    baseline: Decimal
    candidate: Decimal
    delta: Decimal
    delta_percent: Decimal | None


class ModelCostComparison(Schema):
    provider: str
    model: str
    cost_per_request_usd: MetricComparison


class CaseCostComparison(Schema):
    case_id: str
    cost_usd: MetricComparison


class MonthlyProjection(Schema):
    requests: int
    cost_usd: MetricComparison


class OutcomeMetrics(Schema):
    total_tasks: int = Field(ge=0)
    successful_tasks: int = Field(ge=0)
    failed_tasks: int = Field(ge=0)
    # Completed tasks without a comparable quality score. They are counted as successes in
    # these metrics, as in the ECSO definition, and make outcome-based policy limits unknown.
    unscored_tasks: int = Field(default=0, ge=0)
    success_rate_percent: Decimal = Field(ge=0, le=100)
    cost_per_task_usd: Decimal = Field(ge=0)
    # ECSO; None when there were no successful tasks (undefined, not "free").
    cost_per_successful_task_usd: Decimal | None = Field(ge=0)
    wasted_spend_usd: Decimal = Field(ge=0)
    wasted_spend_percent: Decimal = Field(ge=0, le=100)
    efficiency_score: Decimal = Field(ge=0)


class OutcomeEconomics(Schema):
    baseline: OutcomeMetrics
    candidate: OutcomeMetrics
    cost_per_successful_task: MetricComparison | None
    success_rate: MetricComparison
    wasted_spend: MetricComparison
    marginal_cost_per_success_usd: Decimal | None = None
    summary: str = Field(min_length=1)


class PolicyResult(Schema):
    status: Literal["not_evaluated", "pass", "fail", "inconclusive"]
    violations: list[str]
    unknowns: list[str] = Field(default_factory=list)


class ComparisonReport(Schema):
    baseline: str
    candidate: str
    cases_compared: int
    pricing_version: str
    cost_per_request_usd: MetricComparison
    mean_latency_ms: MetricComparison
    quality_score: MetricComparison | None
    quality_cases_compared: int
    case_costs: list[CaseCostComparison]
    model_costs: list[ModelCostComparison]
    monthly_projection: MonthlyProjection | None
    policy: PolicyResult
    assumptions: list[str]
    outcome_economics: OutcomeEconomics | None = Field(default=None)
