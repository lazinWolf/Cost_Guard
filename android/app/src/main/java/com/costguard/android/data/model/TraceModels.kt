package com.costguard.android.data.model

import com.google.gson.annotations.SerializedName

data class TraceItem(
    @SerializedName("trace_id") val traceId: String,
    @SerializedName("name") val name: String,
    @SerializedName("latency_ms") val latencyMs: Double,
    @SerializedName("status") val status: String,
    @SerializedName("span_count") val spanCount: Int,
    @SerializedName("total_tokens") val totalTokens: Long,
    @SerializedName("total_cost_usd") val totalCostUsd: Double,
    @SerializedName("spans") val spans: List<SpanItem> = emptyList()
)

data class SpanItem(
    @SerializedName("span_id") val spanId: String,
    @SerializedName("trace_id") val traceId: String,
    @SerializedName("parent_span_id") val parentSpanId: String?,
    @SerializedName("name") val name: String,
    @SerializedName("kind") val kind: String,
    @SerializedName("latency_ms") val latencyMs: Double,
    @SerializedName("status") val status: String,
    @SerializedName("attributes") val attributes: Map<String, Any> = emptyMap()
)

data class TracesResponse(
    @SerializedName("traces") val traces: List<TraceItem> = emptyList()
)

/** One saved comparison from GET /api/v1/comparisons. */
data class ComparisonSummary(
    @SerializedName("id") val id: String,
    @SerializedName("baseline_id") val baselineId: String,
    @SerializedName("candidate_id") val candidateId: String,
    @SerializedName("status") val status: String?,
    @SerializedName("created_at") val createdAt: String
)

/** A gate verdict that needs attention, derived from a saved comparison (never sample data). */
data class PolicyAlert(
    val title: String,
    val reference: String,
    val severity: String,
    val message: String,
    val timestamp: String
)
