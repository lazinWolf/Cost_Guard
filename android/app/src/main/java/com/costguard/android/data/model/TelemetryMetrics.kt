package com.costguard.android.data.model

import com.google.gson.annotations.SerializedName

/** Backend metrics. Null means "not measured" (e.g. TTFT without streamed calls), never zero. */
data class TelemetryMetrics(
    @SerializedName("total_traces") val totalTraces: Int = 0,
    @SerializedName("total_spans") val totalSpans: Int = 0,
    @SerializedName("synthetic_traces") val syntheticTraces: Int = 0,
    @SerializedName("simulated_llm_calls") val simulatedLlmCalls: Int = 0,
    @SerializedName("mean_latency_ms") val meanLatencyMs: Double? = null,
    @SerializedName("p50_latency_ms") val p50LatencyMs: Double? = null,
    @SerializedName("p95_latency_ms") val p95LatencyMs: Double? = null,
    @SerializedName("avg_ttft_ms") val avgTtftMs: Double? = null,
    @SerializedName("total_prompt_tokens") val totalPromptTokens: Long = 0,
    @SerializedName("total_completion_tokens") val totalCompletionTokens: Long = 0,
    @SerializedName("total_tokens") val totalTokens: Long = 0,
    @SerializedName("tokens_per_second") val tokensPerSecond: Double? = null,
    @SerializedName("error_rate_percent") val errorRatePercent: Double? = null,
    @SerializedName("total_cost_usd") val totalCostUsd: Double = 0.0
)

data class HealthResponse(
    @SerializedName("status") val status: String = "ok"
)

fun Double?.orNa(): String = this?.toString() ?: "n/a"
