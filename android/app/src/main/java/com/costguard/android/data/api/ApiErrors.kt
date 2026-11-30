package com.costguard.android.data.api

import com.google.gson.JsonParseException
import retrofit2.HttpException
import java.io.IOException
import javax.net.ssl.SSLException

/**
 * Turns a failed API call into a message that is safe to show: it never contains the request
 * URL, headers or credentials.
 */
fun Throwable.toUserMessage(): String = when (this) {
    is HttpException -> when (code()) {
        401 -> "Sign-in required or wrong password. Open Settings and enter the server username and password."
        403 -> "Access denied by the server (HTTP 403)."
        429 -> {
            val wait = response()?.headers()?.get("Retry-After")?.trim()?.toIntOrNull()
            if (wait != null && wait > 0) {
                "Too many attempts (HTTP 429). Wait $wait seconds before trying again."
            } else {
                "Too many failed sign-in attempts (HTTP 429). Wait several minutes (the server blocks sign-ins for up to 15 minutes) before trying again."
            }
        }
        in 500..599 -> "Server error (HTTP ${code()}). Try again shortly."
        else -> "Server returned HTTP ${code()}."
    }
    is JsonParseException ->
        "Unexpected response from the server. Check that the URL points at CostGuard."
    // SSLException extends IOException, so it must come first.
    is SSLException ->
        "Secure connection failed. The server's HTTPS certificate may not be ready yet, or the URL scheme is wrong."
    is IOException -> "Cannot reach the server. Check the URL and your network connection."
    else -> "Unexpected error: ${javaClass.simpleName}"
}

/** 401/403/429: repeating the request with the same credentials cannot succeed and may be throttled. */
fun Throwable.blocksFurtherCalls(): Boolean =
    this is HttpException && (code() == 401 || code() == 403 || code() == 429)
