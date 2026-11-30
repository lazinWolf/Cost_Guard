package com.costguard.android.data.api

import com.costguard.android.data.model.ComparisonSummary
import com.costguard.android.data.model.HealthResponse
import com.costguard.android.data.model.TelemetryMetrics
import com.costguard.android.data.model.TraceItem
import com.costguard.android.data.model.TracesResponse
import retrofit2.http.GET
import retrofit2.http.Headers
import retrofit2.http.Path
import retrofit2.http.Query

// Every call asks for JSON explicitly: with sign-in on, the server redirects HTML-accepting GETs
// to /login. (Retrofit's @Headers applies to methods only, so it is repeated on each.)
private const val JSON = "Accept: application/json"

interface CostGuardApiService {

    @Headers(JSON)
    @GET("health")
    suspend fun getHealth(): HealthResponse

    @Headers(JSON)
    @GET("api/v1/observability/metrics")
    suspend fun getTelemetryMetrics(): TelemetryMetrics

    @Headers(JSON)
    @GET("api/v1/observability/traces")
    suspend fun getTraces(
        @Query("limit") limit: Int = 25,
        @Query("status") status: String? = null
    ): TracesResponse

    @Headers(JSON)
    @GET("api/v1/observability/traces/{trace_id}")
    suspend fun getTraceDetail(
        @Path("trace_id") traceId: String
    ): TraceItem

    /** Saved gate verdicts (pass / fail / inconclusive), newest first. */
    @Headers(JSON)
    @GET("api/v1/comparisons")
    suspend fun getComparisons(): List<ComparisonSummary>
}
