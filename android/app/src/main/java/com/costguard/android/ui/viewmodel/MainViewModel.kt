package com.costguard.android.ui.viewmodel

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.costguard.android.data.api.ApiClient
import com.costguard.android.data.api.blocksFurtherCalls
import com.costguard.android.data.api.toUserMessage
import com.costguard.android.data.model.ComparisonSummary
import com.costguard.android.data.model.PolicyAlert
import com.costguard.android.data.model.TelemetryMetrics
import com.costguard.android.data.model.TraceItem
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

data class DashboardUiState(
    val isLoading: Boolean = false,
    /** Null until the server has answered: shown as "n/a", never as zeros. */
    val metrics: TelemetryMetrics? = null,
    val traces: List<TraceItem> = emptyList(),
    val alerts: List<PolicyAlert> = emptyList(),
    val selectedTrace: TraceItem? = null,
    val serverStatus: String = "Connecting...",
    val errorMessage: String? = null
)

class MainViewModel : ViewModel() {

    private val _uiState = MutableStateFlow(DashboardUiState())
    val uiState: StateFlow<DashboardUiState> = _uiState.asStateFlow()

    init {
        loadData()
    }

    fun loadData() {
        viewModelScope.launch {
            _uiState.value = _uiState.value.copy(isLoading = true, errorMessage = null)
            val api = ApiClient.getService()

            // /health needs no credentials, so it tells "server down" apart from "sign-in needed".
            val health = try {
                api.getHealth().status
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                "offline"
            }

            var error: String? = null
            var metrics: TelemetryMetrics? = null
            var traces: List<TraceItem>? = null
            var alerts: List<PolicyAlert>? = null

            // Each endpoint may fail on its own (e.g. comparisons need the database), so keep going
            // after ordinary errors. Stop on 401/403/429: retrying with the same credentials only
            // burns the server's limited failed-sign-in attempts.
            suspend fun <T> step(call: suspend () -> T): T? = try {
                call()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (error == null) error = e.toUserMessage()
                if (e.blocksFurtherCalls()) throw StopLoading
                null
            }

            try {
                metrics = step { api.getTelemetryMetrics() }
                traces = step { api.getTraces(limit = 20).traces }
                alerts = step { api.getComparisons().mapNotNull(::toAlert) }
            } catch (e: StopLoading) {
                // error already recorded
            }

            _uiState.value = _uiState.value.copy(
                isLoading = false,
                serverStatus = health,
                metrics = metrics ?: _uiState.value.metrics,
                traces = traces ?: _uiState.value.traces,
                alerts = alerts ?: _uiState.value.alerts,
                errorMessage = error
            )
        }
    }

    fun selectTrace(traceId: String) {
        val found = _uiState.value.traces.find { it.traceId == traceId }
        _uiState.value = _uiState.value.copy(selectedTrace = found)
    }

    private fun toAlert(c: ComparisonSummary): PolicyAlert? = when (c.status) {
        "fail" -> PolicyAlert("Gate failed: change blocked", "Report ${c.id.take(8)}", "CRITICAL",
            "Candidate ${c.candidateId.take(8)} breaches the policy against baseline ${c.baselineId.take(8)}.",
            c.createdAt.take(16).replace('T', ' '))
        "inconclusive" -> PolicyAlert("Gate inconclusive: evidence incomplete", "Report ${c.id.take(8)}", "WARNING",
            "The evidence for candidate ${c.candidateId.take(8)} cannot support a verdict (missing usage, failures or unscored cases).",
            c.createdAt.take(16).replace('T', ' '))
        else -> null
    }

    /** Saves URL + credentials and reconnects. Returns an error message if the URL is invalid. */
    fun updateConnection(url: String, username: String, password: String): String? {
        val problem = ApiClient.updateConnection(url, username, password)
        if (problem == null) {
            // Drop data from the previous server so it is not shown under the new one.
            _uiState.value = _uiState.value.copy(
                metrics = null,
                traces = emptyList(),
                alerts = emptyList(),
                selectedTrace = null
            )
            loadData()
        }
        return problem
    }

    private object StopLoading : Exception()
}
