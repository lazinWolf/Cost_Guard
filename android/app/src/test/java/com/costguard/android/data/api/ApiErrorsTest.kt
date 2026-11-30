package com.costguard.android.data.api

import com.google.gson.JsonSyntaxException
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import retrofit2.HttpException
import retrofit2.Response
import java.io.IOException
import javax.net.ssl.SSLHandshakeException

class ApiErrorsTest {

    private fun http(code: Int, retryAfter: String? = null): HttpException {
        val raw = okhttp3.Response.Builder()
            .code(code)
            .message("test")
            .protocol(Protocol.HTTP_1_1)
            .request(Request.Builder().url("http://localhost/").build())
            .apply { if (retryAfter != null) header("Retry-After", retryAfter) }
            .build()
        return HttpException(Response.error<Any>("".toResponseBody(null), raw))
    }

    @Test
    fun unauthorizedMentionsSignInAndPassword() {
        val msg = http(401).toUserMessage()
        assertTrue(msg, msg.contains("Sign-in required"))
        assertTrue(msg, msg.contains("wrong password"))
    }

    @Test
    fun tooManyRequestsWithoutRetryAfter() {
        val msg = http(429).toUserMessage()
        assertTrue(msg, msg.contains("429"))
        assertTrue(msg, msg.contains("Wait several minutes"))
    }

    @Test
    fun tooManyRequestsUsesRetryAfterSeconds() {
        val msg = http(429, retryAfter = "30").toUserMessage()
        assertTrue(msg, msg.contains("30 seconds"))
    }

    @Test
    fun serverErrorsAndOtherCodes() {
        assertTrue(http(503).toUserMessage().contains("Server error (HTTP 503)"))
        assertEquals("Server returned HTTP 404.", http(404).toUserMessage())
    }

    @Test
    fun networkAndTlsFailuresAreDistinguished() {
        assertTrue(IOException("boom").toUserMessage().startsWith("Cannot reach the server"))
        assertTrue(SSLHandshakeException("bad cert").toUserMessage().startsWith("Secure connection failed"))
        assertTrue(JsonSyntaxException("html").toUserMessage().startsWith("Unexpected response"))
    }

    @Test
    fun normalizeUrlAddsSchemeAndSlash() {
        assertEquals("https://136-82-191-177.sslip.io/", ApiClient.normalizeUrl("136-82-191-177.sslip.io"))
        assertEquals("http://10.0.2.2:8000/", ApiClient.normalizeUrl(" http://10.0.2.2:8000 "))
        assertEquals("https://example.com/costguard/", ApiClient.normalizeUrl("https://example.com/costguard"))
        assertNull(ApiClient.normalizeUrl(""))
        assertNull(ApiClient.normalizeUrl("http://"))
        assertNotNull(ApiClient.normalizeUrl("localhost:8000"))
    }
}
