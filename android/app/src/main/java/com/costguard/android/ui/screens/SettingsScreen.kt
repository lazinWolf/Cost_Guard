package com.costguard.android.ui.screens

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material3.*
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.costguard.android.data.api.ApiClient
import com.costguard.android.ui.theme.*
import com.costguard.android.ui.viewmodel.DashboardUiState

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsScreen(
    state: DashboardUiState,
    onSave: (url: String, username: String, password: String) -> String?,
    onBack: () -> Unit
) {
    var urlText by remember { mutableStateOf(ApiClient.getBaseUrl()) }
    var userText by remember { mutableStateOf(ApiClient.getUsername()) }
    var passwordText by remember { mutableStateOf(ApiClient.getPassword()) }
    var showPassword by remember { mutableStateOf(false) }
    // Validation error from the last save attempt (null when none or accepted).
    var saveError by remember { mutableStateOf<String?>(null) }
    var saved by remember { mutableStateOf(false) }
    val sendsPlainText = passwordText.isNotEmpty() && urlText.trim().startsWith("http://", ignoreCase = true)

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text("CostGuard Settings", fontWeight = FontWeight.Bold) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(Icons.AutoMirrored.Filled.ArrowBack, contentDescription = "Back")
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = ForestGreen,
                    titleContentColor = Color.White,
                    navigationIconContentColor = Color.White
                )
            )
        }
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .background(BackgroundLight)
                .padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            Card(
                shape = RoundedCornerShape(12.dp),
                colors = CardDefaults.cardColors(containerColor = Color.White),
                elevation = CardDefaults.cardElevation(2.dp)
            ) {
                Column(modifier = Modifier.padding(16.dp)) {
                    Text("Backend Server Endpoint", fontWeight = FontWeight.Bold, fontSize = 15.sp, color = DarkForest)
                    Spacer(modifier = Modifier.height(6.dp))
                    Text(
                        "Enter the CostGuard server URL. Public deployment: https://136-82-191-177.sslip.io/ " +
                            "(HTTPS). Android Emulator: http://10.0.2.2:8000/. Physical device on your LAN: " +
                            "http://<your-LAN-IP>:8000/.",
                        fontSize = 12.sp,
                        color = Color.Gray
                    )
                    Spacer(modifier = Modifier.height(14.dp))

                    OutlinedTextField(
                        value = urlText,
                        onValueChange = { urlText = it; saved = false },
                        label = { Text("Server Base URL") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri)
                    )

                    Spacer(modifier = Modifier.height(18.dp))
                    Text("Sign-in (optional)", fontWeight = FontWeight.Bold, fontSize = 15.sp, color = DarkForest)
                    Spacer(modifier = Modifier.height(6.dp))
                    Text(
                        "Only needed when the server requires sign-in (the public deployment does). " +
                            "Leave the password empty for a local server without authentication. " +
                            "The password is stored encrypted on this device.",
                        fontSize = 12.sp,
                        color = Color.Gray
                    )
                    Spacer(modifier = Modifier.height(14.dp))

                    OutlinedTextField(
                        value = userText,
                        onValueChange = { userText = it; saved = false },
                        label = { Text("Username") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true,
                        keyboardOptions = KeyboardOptions(
                            keyboardType = KeyboardType.Text,
                            autoCorrect = false
                        )
                    )
                    Spacer(modifier = Modifier.height(10.dp))
                    OutlinedTextField(
                        value = passwordText,
                        onValueChange = { passwordText = it; saved = false },
                        label = { Text("Password") },
                        modifier = Modifier.fillMaxWidth(),
                        singleLine = true,
                        visualTransformation = if (showPassword) VisualTransformation.None else PasswordVisualTransformation(),
                        keyboardOptions = KeyboardOptions(
                            keyboardType = KeyboardType.Password,
                            autoCorrect = false
                        ),
                        trailingIcon = {
                            TextButton(onClick = { showPassword = !showPassword }) {
                                Text(if (showPassword) "Hide" else "Show", fontSize = 12.sp)
                            }
                        }
                    )

                    if (sendsPlainText) {
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(
                            "Warning: this URL uses http://, so the password is sent unencrypted. " +
                                "Use https:// for anything beyond a local test.",
                            fontSize = 12.sp,
                            color = AccentRose
                        )
                    }

                    Spacer(modifier = Modifier.height(14.dp))

                    Button(
                        onClick = {
                            val problem = onSave(urlText, userText, passwordText)
                            saveError = problem
                            saved = problem == null
                            if (problem == null) {
                                // Show the values as they were actually applied (scheme, slash, default user).
                                urlText = ApiClient.getBaseUrl()
                                userText = ApiClient.getUsername()
                            }
                        },
                        colors = ButtonDefaults.buttonColors(containerColor = ForestGreen),
                        shape = RoundedCornerShape(8.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Text("Save & Reconnect")
                    }

                    if (passwordText.isNotEmpty()) {
                        TextButton(
                            onClick = {
                                passwordText = ""
                                val problem = onSave(urlText, userText, "")
                                saveError = problem
                                saved = problem == null
                            },
                            modifier = Modifier.fillMaxWidth()
                        ) {
                            Text("Clear saved password", color = AccentRose)
                        }
                    }

                    saveError?.let {
                        Spacer(modifier = Modifier.height(8.dp))
                        Text(it, fontSize = 12.sp, color = AccentRose, fontWeight = FontWeight.SemiBold)
                    }
                    if (saved) {
                        Spacer(modifier = Modifier.height(8.dp))
                        when {
                            state.isLoading ->
                                Text("Saved. Connecting...", fontSize = 12.sp, color = Color.Gray)
                            state.errorMessage != null ->
                                Text("Saved, but: ${state.errorMessage}", fontSize = 12.sp, color = AccentRose, fontWeight = FontWeight.SemiBold)
                            else ->
                                Text("Saved. Connected to the server.", fontSize = 12.sp, color = ForestGreen, fontWeight = FontWeight.SemiBold)
                        }
                    }
                }
            }

            Card(
                shape = RoundedCornerShape(12.dp),
                colors = CardDefaults.cardColors(containerColor = Color.White),
                elevation = CardDefaults.cardElevation(2.dp)
            ) {
                Column(modifier = Modifier.padding(16.dp)) {
                    Text("About CostGuard Mobile", fontWeight = FontWeight.Bold, fontSize = 15.sp, color = DarkForest)
                    Spacer(modifier = Modifier.height(6.dp))
                    Text("Version: 1.0.0 (AI DevOps Edition)", fontSize = 13.sp, color = Color.Gray)
                    Text("Author: Nishchay Vashishtha", fontSize = 13.sp, color = Color.Gray)
                    Text("Course: AI DevOps (CSE 4011)", fontSize = 13.sp, color = Color.Gray)
                    Text("Standards: OpenTelemetry 1.25.0, W3C TraceContext", fontSize = 13.sp, color = Color.Gray)
                }
            }
        }
    }
}
