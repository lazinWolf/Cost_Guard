package com.costguard.android.data.api

import android.content.Context
import com.costguard.android.BuildConfig
import com.costguard.android.data.auth.ConnectionSettings
import com.costguard.android.data.auth.CredentialStore
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.logging.HttpLoggingInterceptor
import retrofit2.Retrofit
import retrofit2.converter.gson.GsonConverterFactory
import java.util.concurrent.TimeUnit

object ApiClient {

    /** Android emulator -> host machine. Public deployments use an https:// URL set in Settings. */
    const val DEFAULT_URL = "http://10.0.2.2:8000/"

    private var store: CredentialStore? = null
    private var currentBaseUrl: String = DEFAULT_URL
    private var username: String = CredentialStore.DEFAULT_USERNAME
    private var password: String = ""
    private var service: CostGuardApiService? = null

    /** Loads saved settings. Call once from `Application.onCreate`. */
    @Synchronized
    fun init(context: Context) {
        val s = CredentialStore(context)
        store = s
        val saved = s.load(DEFAULT_URL)
        currentBaseUrl = normalizeUrl(saved.baseUrl) ?: DEFAULT_URL
        username = saved.username
        password = saved.password
        service = null
    }

    @Synchronized
    fun getBaseUrl(): String = currentBaseUrl

    @Synchronized
    fun getUsername(): String = username

    @Synchronized
    fun getPassword(): String = password

    /**
     * Applies and persists new connection settings. Returns an error message if the URL is not
     * usable (nothing is changed in that case), or null on success.
     */
    @Synchronized
    fun updateConnection(rawUrl: String, newUsername: String, newPassword: String): String? {
        val url = normalizeUrl(rawUrl)
            ?: return "Enter a valid server URL, for example https://host/ or http://10.0.2.2:8000/"
        currentBaseUrl = url
        username = newUsername.trim().ifEmpty { CredentialStore.DEFAULT_USERNAME }
        password = newPassword
        service = null
        store?.save(ConnectionSettings(currentBaseUrl, username, password))
        return null
    }

    @Synchronized
    fun getService(): CostGuardApiService {
        return service ?: createService(currentBaseUrl).also { service = it }
    }

    /** Adds a missing scheme (https) and trailing slash; null if the result is not a valid URL. */
    internal fun normalizeUrl(raw: String): String? {
        val trimmed = raw.trim()
        if (trimmed.isEmpty()) return null
        val withScheme = if ("://" in trimmed) trimmed else "https://$trimmed"
        val parsed = withScheme.toHttpUrlOrNull() ?: return null
        val text = parsed.toString()
        return if (text.endsWith("/")) text else "$text/"
    }

    private fun createService(url: String): CostGuardApiService {
        // BASIC logs only "METHOD url -> status"; no headers or bodies, and nothing in release
        // builds. Authorization and cookie headers are redacted as a second guard in case the
        // level is ever raised.
        val logging = HttpLoggingInterceptor().apply {
            level = if (BuildConfig.DEBUG) HttpLoggingInterceptor.Level.BASIC else HttpLoggingInterceptor.Level.NONE
            redactHeader("Authorization")
            redactHeader("Proxy-Authorization")
            redactHeader("Cookie")
            redactHeader("Set-Cookie")
        }

        val client = OkHttpClient.Builder()
            // Auth is added by an application interceptor that runs after logging, so the logger
            // never sees the header it would otherwise print.
            .addInterceptor(logging)
            .addInterceptor(BasicAuthInterceptor { credentialsSnapshot() })
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .build()

        return Retrofit.Builder()
            .baseUrl(url)
            .client(client)
            .addConverterFactory(GsonConverterFactory.create())
            .build()
            .create(CostGuardApiService::class.java)
    }

    @Synchronized
    private fun credentialsSnapshot(): Pair<String, String> = username to password
}
