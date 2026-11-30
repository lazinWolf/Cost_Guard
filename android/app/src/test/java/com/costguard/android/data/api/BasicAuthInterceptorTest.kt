package com.costguard.android.data.api

import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.Base64

class BasicAuthInterceptorTest {

    private fun recordedAuthHeader(credentials: Pair<String, String>, preset: String? = null): String? {
        val server = MockWebServer()
        server.enqueue(MockResponse().setBody("{}"))
        server.start()
        try {
            val client = OkHttpClient.Builder()
                .addInterceptor(BasicAuthInterceptor { credentials })
                .build()
            val builder = Request.Builder().url(server.url("/api/v1/observability/metrics"))
            if (preset != null) builder.header("Authorization", preset)
            client.newCall(builder.build()).execute().close()
            return server.takeRequest().getHeader("Authorization")
        } finally {
            server.shutdown()
        }
    }

    @Test
    fun addsBasicHeaderWhenPasswordIsSet() {
        val expected = "Basic " + Base64.getEncoder().encodeToString("admin:s3cret".toByteArray())
        assertEquals(expected, recordedAuthHeader("admin" to "s3cret"))
    }

    @Test
    fun encodesNonAsciiCredentialsAsUtf8() {
        val expected = "Basic " + Base64.getEncoder().encodeToString("admïn:päss".toByteArray(Charsets.UTF_8))
        assertEquals(expected, recordedAuthHeader("admïn" to "päss"))
    }

    @Test
    fun addsNoHeaderWhenPasswordIsEmpty() {
        assertNull(recordedAuthHeader("admin" to ""))
    }

    @Test
    fun keepsAnExplicitAuthorizationHeader() {
        assertEquals("Bearer x", recordedAuthHeader("admin" to "s3cret", preset = "Bearer x"))
    }
}
