package io.github.muzammilafroz.phonecam.core.tls

import io.github.muzammilafroz.phonecam.core.TestCerts
import io.github.muzammilafroz.phonecam.core.ip
import mockwebserver3.MockResponse
import okhttp3.ConnectionSpec
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.TlsVersion
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.ServerSocket
import java.net.UnknownHostException
import java.security.Principal
import java.security.cert.Certificate
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLHandshakeException
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.SSLSession
import javax.net.ssl.SSLSessionContext

class PinnedTlsTest {
    private val laptop = TestCerts.laptop
    private val pin = TestCerts.pinOf(laptop)
    private val otherPin = TestCerts.pinOf(TestCerts.other)

    // ------------------------------------------------------------ trust manager

    @Test fun trustManagerAcceptsOnlyThePinnedLeaf() {
        val tm = PinnedTrustManager(pin)
        tm.checkServerTrusted(arrayOf(laptop.certificate), "ECDHE_ECDSA")
        tm.checkServerTrusted(arrayOf(laptop.certificate, TestCerts.other.certificate), "ECDHE_ECDSA") // rest ignored
        try {
            tm.checkServerTrusted(arrayOf(TestCerts.other.certificate), "ECDHE_ECDSA")
            fail("other certificate accepted")
        } catch (e: PinMismatchException) {
            assertTrue(isPinMismatch(e))
        }
        // The pinned cert NOT in first position doesn't count.
        try {
            tm.checkServerTrusted(arrayOf(TestCerts.other.certificate, laptop.certificate), "ECDHE_ECDSA")
            fail("pinned cert in second position accepted")
        } catch (_: PinMismatchException) {
        }
    }

    @Test fun trustManagerRefusesEmptyChainsAndClients() {
        val tm = PinnedTrustManager(pin)
        for (chain in listOf(null, emptyArray<X509Certificate>())) {
            try {
                tm.checkServerTrusted(chain, "RSA")
                fail("empty chain accepted")
            } catch (e: CertificateException) {
                assertFalse(e is PinMismatchException)
            }
        }
        try {
            tm.checkClientTrusted(arrayOf(laptop.certificate), "RSA")
            fail("client accepted")
        } catch (_: CertificateException) {
        }
        assertEquals(0, tm.acceptedIssuers.size)
    }

    @Test fun trustManagerIgnoresValidityDates() {
        val day = TimeUnit.DAYS.toMillis(1)
        val now = System.currentTimeMillis()
        val expired = HeldCertificate.Builder().validityInterval(now - 900 * day, now - 100 * day).ecdsa256().build()
        PinnedTrustManager(TestCerts.pinOf(expired)).checkServerTrusted(arrayOf(expired.certificate), "ECDHE_ECDSA")
    }

    @Test fun isPinMismatchLooksThroughCauses() {
        val wrapped = SSLHandshakeException("handshake failed").apply { initCause(IOException(PinMismatchException("x"))) }
        assertTrue(isPinMismatch(wrapped))
        assertFalse(isPinMismatch(SSLHandshakeException("other")))
        assertFalse(isPinMismatch(null))
    }

    // ------------------------------------------------------------ hostname verifier

    @Test fun hostnameVerifierAcceptsAnyHostWhenThePinMatches() {
        val v = PinnedHostnameVerifier(pin)
        val session = FakeSession(arrayOf(laptop.certificate))
        for (host in listOf("192.168.43.5", "10.42.0.2", "127.0.0.2", "localhost", "anything.example", "", null)) {
            assertTrue("host $host", v.verify(host, session))
        }
    }

    @Test fun hostnameVerifierRejectsEverythingElse() {
        val v = PinnedHostnameVerifier(pin)
        assertFalse(v.verify("192.168.43.5", FakeSession(arrayOf(TestCerts.other.certificate))))
        assertFalse(v.verify("192.168.43.5", FakeSession(arrayOf(TestCerts.other.certificate, laptop.certificate))))
        assertFalse(v.verify("192.168.43.5", FakeSession(emptyArray())))
        assertFalse(v.verify("192.168.43.5", FakeSession(null))) // throws SSLPeerUnverifiedException
        assertFalse(v.verify("192.168.43.5", null))
    }

    // ------------------------------------------------------------ real connections

    @Test fun pinnedClientWorksForAnAddressThatIsNotInTheCertificate() {
        // The certificate names only localhost/127.0.0.1; 127.0.0.2 proves the verifier is used.
        TestCerts.httpsServer(laptop, "127.0.0.2").use { server ->
            server.enqueue(MockResponse.Builder().body("hi").build())
            val response = PinnedTls.client(pin).newCall(Request.Builder().url("https://127.0.0.2:${server.port}/").build()).execute()
            response.use { assertEquals("hi", it.body.string()) }
        }
    }

    @Test fun ordinaryHostnameCheckWouldFailThere() {
        // Sanity check of the test above: trusting the certificate the normal way isn't enough.
        TestCerts.httpsServer(laptop, "127.0.0.2").use { server ->
            server.enqueue(MockResponse.Builder().body("hi").build())
            val trust = HandshakeCertificates.Builder().addTrustedCertificate(laptop.certificate).build()
            val normal = OkHttpClient.Builder().sslSocketFactory(trust.sslSocketFactory(), trust.trustManager)
                .proxy(Proxy.NO_PROXY).build()
            try {
                normal.newCall(Request.Builder().url("https://127.0.0.2:${server.port}/").build()).execute().close()
                fail("hostname check passed unexpectedly")
            } catch (_: SSLPeerUnverifiedException) {
            }
        }
    }

    @Test fun pinnedClientRefusesAnotherCertificate() {
        TestCerts.httpsServer(laptop).use { server ->
            server.enqueue(MockResponse.Builder().body("hi").build())
            try {
                PinnedTls.client(otherPin).newCall(Request.Builder().url("https://127.0.0.1:${server.port}/").build()).execute().close()
                fail("connected with the wrong pin")
            } catch (e: IOException) {
                assertTrue("expected a pin mismatch, got $e", isPinMismatch(e))
            }
            assertEquals(0, server.requestCount)
        }
    }

    @Test fun pinnedClientDoesNotFollowRedirects() {
        TestCerts.httpsServer(laptop).use { server ->
            server.enqueue(MockResponse.Builder().code(302).addHeader("Location", "https://127.0.0.1:${server.port}/other").build())
            server.enqueue(MockResponse.Builder().body("followed").build())
            val r = PinnedTls.client(pin).newCall(Request.Builder().url("https://127.0.0.1:${server.port}/").build()).execute()
            r.use { assertEquals(302, it.code) }
            assertEquals(1, server.requestCount)
        }
    }

    @Test fun pinnedClientSettings() {
        val c = PinnedTls.client(pin)
        assertEquals(1, c.connectionSpecs.size)
        val spec = c.connectionSpecs[0]
        assertTrue(spec.isTls)
        assertFalse(c.connectionSpecs.contains(ConnectionSpec.CLEARTEXT))
        assertEquals(listOf(TlsVersion.TLS_1_3, TlsVersion.TLS_1_2), spec.tlsVersions)
        assertFalse(c.followRedirects)
        assertFalse(c.followSslRedirects)
        assertEquals(Proxy.NO_PROXY, c.proxy)
        assertEquals(null, c.cache)
        assertFalse(c.retryOnConnectionFailure)
        assertTrue(c.hostnameVerifier is PinnedHostnameVerifier)
        assertTrue(c.x509TrustManager is PinnedTrustManager)
        assertEquals(Ipv4OnlyDns, c.dns)
        // A base client's timeouts are kept; security settings are still replaced.
        val base = OkHttpClient.Builder().connectTimeout(123, TimeUnit.MILLISECONDS).followRedirects(true).build()
        val derived = PinnedTls.client(pin, null, base)
        assertEquals(123, derived.connectTimeoutMillis)
        assertFalse(derived.followRedirects)
        assertEquals(PinnedTls.WEBSOCKET_CLOSE_TIMEOUT_MS.toInt(), derived.webSocketCloseTimeout)
    }

    @Test fun aBaseClientsInterceptorsListenersAndSocketsAreNotInherited() {
        val calls = java.util.concurrent.atomic.AtomicInteger()
        val logging = okhttp3.Interceptor { chain -> calls.incrementAndGet(); chain.proceed(chain.request()) }
        val events = object : okhttp3.EventListener() {
            override fun callStart(call: okhttp3.Call) { calls.incrementAndGet() }
        }
        val wifiBound = object : javax.net.SocketFactory() { // stands in for a Wi-Fi Network's factory
            private val d = javax.net.SocketFactory.getDefault()
            override fun createSocket(): java.net.Socket { calls.incrementAndGet(); return d.createSocket() }
            override fun createSocket(h: String?, p: Int) = d.createSocket(h, p)
            override fun createSocket(h: String?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp)
            override fun createSocket(h: InetAddress?, p: Int) = d.createSocket(h, p)
            override fun createSocket(h: InetAddress?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp)
        }
        val base = OkHttpClient.Builder()
            .addInterceptor(logging)
            .addNetworkInterceptor(logging)
            .eventListener(events)
            .authenticator { _, _ -> throw AssertionError("never authenticate") }
            .socketFactory(wifiBound)
            .build()
        val c = PinnedTls.client(pin, null, base)
        assertEquals(emptyList<okhttp3.Interceptor>(), c.interceptors)
        assertEquals(emptyList<okhttp3.Interceptor>(), c.networkInterceptors)
        assertEquals(okhttp3.Authenticator.NONE, c.authenticator)
        // null = the default factory, never the base client's (possibly Wi-Fi-bound) one.
        assertTrue((c.socketFactory as NoDelaySocketFactory).delegate === javax.net.SocketFactory.getDefault())
        TestCerts.httpsServer(laptop).use { server ->
            server.enqueue(MockResponse.Builder().code(401).body("no").build())
            c.newCall(Request.Builder().url("https://127.0.0.1:${server.port}/").build()).execute().use { assertEquals(401, it.code) }
            assertEquals(1, server.requestCount)
        }
        assertEquals("no interceptor, listener or base socket factory was used", 0, calls.get())
    }

    @Test fun everySocketHasTcpNoDelay() {
        PinnedTls.client(pin).socketFactory.createSocket().use { assertTrue(it.tcpNoDelay) }
        // A network-specific factory (Android: the Wi-Fi Network's) is still used underneath.
        var created = 0
        val counting = object : javax.net.SocketFactory() {
            private val d = javax.net.SocketFactory.getDefault()
            override fun createSocket(): java.net.Socket = d.createSocket().also { created++ }
            override fun createSocket(h: String?, p: Int) = d.createSocket(h, p)
            override fun createSocket(h: String?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp)
            override fun createSocket(h: InetAddress?, p: Int) = d.createSocket(h, p)
            override fun createSocket(h: InetAddress?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp)
        }
        val c = PinnedTls.client(pin, counting)
        assertTrue(c.socketFactory is NoDelaySocketFactory)
        c.socketFactory.createSocket().use { assertTrue(it.tcpNoDelay) }
        assertEquals(1, created)
        // Passing a pinned client's factory again doesn't wrap twice.
        val again = PinnedTls.client(pin, c.socketFactory, c)
        assertTrue(again.socketFactory === c.socketFactory)
        // And real connections work through it.
        TestCerts.httpsServer(laptop).use { server ->
            server.enqueue(MockResponse.Builder().body("ok").build())
            c.newCall(Request.Builder().url("https://127.0.0.1:${server.port}/").build()).execute().use { assertEquals(200, it.code) }
            assertEquals(2, created)
        }
    }

    @Test fun cleartextIsRefused() {
        try {
            PinnedTls.client(pin).newCall(Request.Builder().url("http://127.0.0.1:9/").build()).execute().close()
            fail("cleartext allowed")
        } catch (_: IOException) {
        }
    }

    @Test fun dnsOnlyResolvesIpv4Literals() {
        assertEquals(listOf(InetAddress.getByAddress(byteArrayOf(10, 42, 0, 2))), Ipv4OnlyDns.lookup("10.42.0.2"))
        for (name in listOf("localhost", "example.com", "::1", "10.42.0")) {
            try {
                Ipv4OnlyDns.lookup(name)
                fail("resolved $name")
            } catch (_: UnknownHostException) {
            }
        }
    }

    // ------------------------------------------------------------ probe

    @Test fun probeTrueOnlyForThePinnedServer() {
        TestCerts.httpsServer(laptop, "127.0.0.2").use { server ->
            assertTrue(PinnedTls.probe(ip("127.0.0.2"), server.port, pin, 350))
            assertFalse(PinnedTls.probe(ip("127.0.0.2"), server.port, otherPin, 350))
        }
    }

    @Test fun probeFalseForClosedPortsAndBadPorts() {
        val port = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { it.localPort } // now closed
        assertFalse(PinnedTls.probe(ip("127.0.0.1"), port, pin, 350))
        assertFalse(PinnedTls.probe(ip("127.0.0.1"), 0, pin, 350))
        assertFalse(PinnedTls.probe(ip("127.0.0.1"), 70000, pin, 350))
    }

    @Test fun probeGivesUpOnASilentServer() {
        ServerSocket().use { silent ->
            silent.bind(InetSocketAddress(InetAddress.getByName("127.0.0.1"), 0), 5)
            val start = System.nanoTime()
            assertFalse(PinnedTls.probe(ip("127.0.0.1"), silent.localPort, pin, 350))
            val ms = (System.nanoTime() - start) / 1_000_000
            assertTrue("took $ms ms", ms < PinnedTls.PROBE_HANDSHAKE_TIMEOUT_MS + 2_000)
        }
    }

    @Test fun sslContextUsesThePinnedTrustManager() {
        assertNotNull(PinnedTls.sslContext(pin).socketFactory)
    }

    /** A minimal SSLSession: only peerCertificates matters to the verifier. */
    private class FakeSession(private val certs: Array<Certificate>?) : SSLSession {
        override fun getPeerCertificates(): Array<Certificate> = certs ?: throw SSLPeerUnverifiedException("none")
        override fun getId(): ByteArray = ByteArray(0)
        override fun getSessionContext(): SSLSessionContext? = null
        override fun getCreationTime(): Long = 0
        override fun getLastAccessedTime(): Long = 0
        override fun invalidate() {}
        override fun isValid(): Boolean = true
        override fun putValue(name: String?, value: Any?) {}
        override fun getValue(name: String?): Any? = null
        override fun removeValue(name: String?) {}
        override fun getValueNames(): Array<String> = emptyArray()
        override fun getLocalCertificates(): Array<Certificate>? = null
        @Deprecated("legacy")
        @Suppress("DEPRECATION")
        override fun getPeerCertificateChain(): Array<javax.security.cert.X509Certificate> = throw UnsupportedOperationException()
        override fun getPeerPrincipal(): Principal? = null
        override fun getLocalPrincipal(): Principal? = null
        override fun getCipherSuite(): String = "TLS_AES_128_GCM_SHA256"
        override fun getProtocol(): String = "TLSv1.3"
        override fun getPeerHost(): String? = null
        override fun getPeerPort(): Int = -1
        override fun getPacketBufferSize(): Int = 16_384
        override fun getApplicationBufferSize(): Int = 16_384
    }
}
