package com.costguard.android.ui.viewmodel

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.costguard.android.data.api.ApiClient
import com.costguard.android.data.model.ComparisonSummary
import com.costguard.android.data.model.PolicyAlert
import com.costguard.android.data.model.TelemetryMetrics
import com.costguard.android.data.model.TraceItem
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

data class DashboardUiState(
    val isLoading: Boolean = false,
    val metrics: TelemetryMetrics = TelemetryMetrics(),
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
            try {
                val api = ApiClient.getService()
                val health = try { api.getHealth().status } catch (e: Exception) { "offline" }
                val metrics = try { api.getTelemetryMetrics() } catch (e: Exception) { TelemetryMetrics() }
                val traces = try { api.getTraces(limit = 20).traces } catch (e: Exception) { emptyList() }
                val alerts = try { api.getComparisons().mapNotNull(::toAlert) } catch (e: Exception) { emptyList() }

                _uiState.value = _uiState.value.copy(
                    isLoading = false,
                    serverStatus = health,
                    metrics = metrics,
                    traces = traces,
                    alerts = alerts
                )
            } catch (e: Exception) {
                _uiState.value = _uiState.value.copy(
                    isLoading = false,
                    serverStatus = "offline",
                    errorMessage = e.localizedMessage ?: "Failed to connect to CostGuard backend"
                )
            }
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

    fun updateServerUrl(url: String) {
        try {
            ApiClient.updateBaseUrl(url.trim())
        } catch (e: IllegalArgumentException) {
            // Retrofit rejects malformed base URLs; keep the previous server and say why.
            _uiState.value = _uiState.value.copy(errorMessage = "Invalid server URL: ${e.localizedMessage}")
            return
        }
        loadData()
    }
}
