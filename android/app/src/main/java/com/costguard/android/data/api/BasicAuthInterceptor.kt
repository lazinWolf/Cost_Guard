package com.costguard.android.data.api

import okhttp3.Credentials
import okhttp3.Interceptor
import okhttp3.Response
import java.nio.charset.StandardCharsets

/**
 * Adds `Authorization: Basic base64(user:password)` to every request while a password is set.
 *
 * Credentials are read through [credentials] on each call, so changing them in Settings takes
 * effect without rebuilding the HTTP client. With an empty password no header is added, which
 * keeps the app working against the unauthenticated local/Compose backend.
 *
 * OkHttp drops the Authorization header when a redirect leaves the original host, so the
 * credentials are not forwarded to other hosts.
 */
class BasicAuthInterceptor(
    private val credentials: () -> Pair<String, String>
) : Interceptor {

    override fun intercept(chain: Interceptor.Chain): Response {
        val (user, password) = credentials()
        val request = chain.request()
        if (password.isEmpty() || request.header("Authorization") != null) {
            return chain.proceed(request)
        }
        val authed = request.newBuilder()
            .header("Authorization", Credentials.basic(user, password, StandardCharsets.UTF_8))
            .build()
        return chain.proceed(authed)
    }
}
