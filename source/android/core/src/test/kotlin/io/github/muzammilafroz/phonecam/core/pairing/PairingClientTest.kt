package io.github.muzammilafroz.phonecam.core.pairing

import io.github.muzammilafroz.phonecam.core.TestCerts
import io.github.muzammilafroz.phonecam.core.ip
import io.github.muzammilafroz.phonecam.core.net.UnreachableKind
import io.github.muzammilafroz.phonecam.core.protocol.Json
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.util.concurrent.TimeUnit

class PairingClientTest {
    private lateinit var server: MockWebServer
    private val pin = TestCerts.pinOf(TestCerts.laptop)
    private val code = "Abc_def-0123456789xyz1"
    private val name = "Pixel 9 (app)"

    @Before fun setUp() {
        server = TestCerts.httpsServer(TestCerts.laptop)
    }

    @After fun tearDown() {
        server.close()
    }

    private fun respond(code: Int, body: String = "", vararg headers: Pair<String, String>) {
        val b = MockResponse.Builder().code(code).body(body)
        headers.forEach { (k, v) -> b.addHeader(k, v) }
        server.enqueue(b.build())
    }

    private fun pair(client: PairingClient = PairingClient(), port: Int = server.port, pinToUse: io.github.muzammilafroz.phonecam.core.tls.Fingerprint = pin) =
        client.pair(ip("127.0.0.1"), port, code, name, pinToUse, userAgent = "PhoneCam-Android/1.0.0 (Android 16; Test)")

    @Test fun successSendsTheRightRequest() {
        respond(200, """{"token":"T0k3n-secret","device_id":"d1","device_name":"Pixel 9 (app)","laptop":"test-laptop"}""", "Content-Type" to "application/json")
        val r = pair()
        assertEquals(PairResult.Success("T0k3n-secret", "d1", "Pixel 9 (app)", "test-laptop"), r)
        assertFalse(r.toString().contains("T0k3n-secret"))
        val req = server.takeRequest(5, TimeUnit.SECONDS)!!
        assertEquals("POST", req.method)
        assertEquals("/api/pair", req.url.encodedPath)
        assertTrue(req.headers["Content-Type"]!!.startsWith("application/json"))
        assertNull("no Origin header", req.headers["Origin"])
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Test)", req.headers["User-Agent"])
        val body = Json.parseObject(req.body!!.utf8())!!
        assertEquals(code, body.string("code"))
        assertEquals(name, body.string("name"))
        assertTrue(req.bodySize <= PairingClient.MAX_BODY_BYTES)
    }

    @Test fun mapsErrorStatuses() {
        respond(401, """{"error":"invalid_code"}""")
        assertEquals(PairResult.InvalidCode, pair())
        respond(400, """{"error":"bad_request"}""")
        assertEquals(PairResult.BadRequest, pair())
        respond(500, """{"error":"server_error"}""")
        assertEquals(PairResult.ServerError, pair())
        respond(418, "teapot")
        assertEquals(PairResult.Unexpected(418), pair())
        respond(404, "Not found.\n")
        assertEquals(PairResult.Unexpected(404), pair())
    }

    @Test fun rateLimitedReadsBodyThenHeader() {
        respond(429, """{"error":"rate_limited","retry_after":120}""", "Retry-After" to "99")
        assertEquals(PairResult.RateLimited(120), pair())
        respond(429, "slow down", "Retry-After" to "45")
        assertEquals(PairResult.RateLimited(45), pair())
        respond(429, "")
        assertEquals(PairResult.RateLimited(PairingClient.DEFAULT_RETRY_AFTER_S), pair())
        respond(429, """{"retry_after":999999}""")
        assertEquals(PairResult.RateLimited(PairingClient.MAX_RETRY_AFTER_S), pair())
        respond(429, """{"retry_after":0}""")
        assertEquals(PairResult.RateLimited(1), pair())
    }

    @Test fun forbiddenIsNeverAssumedToBeJson() {
        val text = "PhoneCam only accepts the phone whose hotspot this laptop is connected to.\n"
        respond(403, text, "Content-Type" to "text/plain")
        assertEquals(PairResult.Refused(text.trim(), byOrigin = false), pair())
        respond(403, """{"error":"forbidden"}""", "Content-Type" to "application/json")
        val r = pair() as PairResult.Refused
        assertTrue(r.byOrigin)
        respond(403, "")
        assertEquals(PairResult.Refused("", byOrigin = false), pair())
        respond(403, "x".repeat(5000))
        assertEquals(PairingClient.MAX_REFUSED_TEXT, (pair() as PairResult.Refused).text.length)
    }

    @Test fun malformedSuccessIsUnexpected() {
        respond(200, "not json")
        assertEquals(PairResult.Unexpected(200), pair())
        respond(200, """{"device_id":"d1"}""")
        assertEquals(PairResult.Unexpected(200), pair())
        respond(200, """{"token":""}""")
        assertEquals(PairResult.Unexpected(200), pair())
        respond(200, """{"token":"${"t".repeat(513)}"}""")
        assertEquals(PairResult.Unexpected(200), pair())
        respond(200, """{"token":42}""")
        assertEquals(PairResult.Unexpected(200), pair())
        // Missing optional fields are fine.
        respond(200, """{"token":"t"}""")
        assertEquals(PairResult.Success("t", "", "", ""), pair())
    }

    @Test fun redirectsAreNotFollowed() {
        respond(302, "", "Location" to "https://127.0.0.1:${server.port}/api/pair2")
        respond(200, """{"token":"t"}""")
        assertEquals(PairResult.Unexpected(302), pair())
        assertEquals(1, server.requestCount)
    }

    @Test fun wrongCertificateSendsNothing() {
        respond(200, """{"token":"t"}""")
        assertEquals(PairResult.CertificateMismatch, pair(pinToUse = TestCerts.pinOf(TestCerts.other)))
        assertEquals(0, server.requestCount)
    }

    @Test fun worksOnAnAddressThatIsNotInTheCertificate() {
        TestCerts.httpsServer(TestCerts.laptop, "127.0.0.2").use { s2 ->
            s2.enqueue(MockResponse.Builder().body("""{"token":"t","laptop":"L"}""").build())
            val r = PairingClient().pair(ip("127.0.0.2"), s2.port, code, name, pin)
            assertEquals(PairResult.Success("t", "", "", "L"), r)
        }
    }

    @Test fun closedPortIsUnreachableRefused() {
        val port = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { it.localPort }
        assertEquals(PairResult.Unreachable(UnreachableKind.REFUSED), pair(port = port))
    }

    @Test fun silentServerTimesOut() {
        ServerSocket().use { silent ->
            silent.bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 5)
            val base = OkHttpClient.Builder().connectTimeout(300, TimeUnit.MILLISECONDS)
                .readTimeout(300, TimeUnit.MILLISECONDS).writeTimeout(300, TimeUnit.MILLISECONDS).build()
            assertEquals(PairResult.Unreachable(UnreachableKind.TIMEOUT), pair(client = PairingClient(base), port = silent.localPort))
        }
    }

    @Test fun nonAsciiUserAgentIsMadeSafeForTheHeader() {
        respond(200, """{"token":"t"}""")
        // A model name with "é" (e.g. if the app forgot DeviceName.userAgent's cleaning) must not crash.
        val r = PairingClient().pair(ip("127.0.0.1"), server.port, code, name, pin, userAgent = "PhoneCam-Android/1.0 (Android 16; Caf\u00e9\u0007 X)")
        assertEquals(PairResult.Success("t", "", "", ""), r)
        assertEquals("PhoneCam-Android/1.0 (Android 16; Caf? X)", server.takeRequest(5, TimeUnit.SECONDS)!!.headers["User-Agent"])
    }

    @Test fun unexpectedLibraryErrorsAreReportedNotThrown() {
        val broken = object : javax.net.SocketFactory() {
            override fun createSocket(): java.net.Socket = throw IllegalStateException("boom")
            override fun createSocket(h: String?, p: Int): java.net.Socket = throw IllegalStateException("boom")
            override fun createSocket(h: String?, p: Int, a: InetAddress?, lp: Int): java.net.Socket = throw IllegalStateException("boom")
            override fun createSocket(h: InetAddress?, p: Int): java.net.Socket = throw IllegalStateException("boom")
            override fun createSocket(h: InetAddress?, p: Int, a: InetAddress?, lp: Int): java.net.Socket = throw IllegalStateException("boom")
        }
        val r = PairingClient().pair(ip("127.0.0.1"), server.port, code, name, pin, socketFactory = broken)
        assertEquals(PairResult.Unreachable(UnreachableKind.OTHER), r)
    }

    @Test fun aBaseClientsInterceptorsNeverSeeTheCode() {
        respond(200, """{"token":"t"}""")
        val seen = java.util.concurrent.atomic.AtomicInteger()
        val logging = okhttp3.Interceptor { chain -> seen.incrementAndGet(); chain.proceed(chain.request()) }
        val base = OkHttpClient.Builder().addInterceptor(logging).addNetworkInterceptor(logging).build()
        assertEquals(PairResult.Success("t", "", "", ""), pair(client = PairingClient(base)))
        assertEquals(0, seen.get())
    }
}
