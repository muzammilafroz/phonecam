package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.pairing.PairResult
import io.github.muzammilafroz.phonecam.core.pairing.PairingClient
import io.github.muzammilafroz.phonecam.core.protocol.CloseAction
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import io.github.muzammilafroz.phonecam.core.tls.PinnedTrustManager
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.tls.HeldCertificate
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Assume.assumeTrue
import org.junit.BeforeClass
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestName
import org.junit.rules.Timeout
import java.net.Proxy
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLPeerUnverifiedException

/** Brief 9.2: pinning (wrong fingerprint, 127.0.0.2 outside the SAN) and pairing codes. */
class PairingE2eTest {
    @get:Rule val timeout: Timeout = Timeout.seconds(90)
    @get:Rule val testName = TestName()
    private val closer = Closer()

    @After fun tearDown() = closer.close()

    companion object {
        /** The synthetic frames are made here, outside every test's real-time waits. */
        @JvmStatic @BeforeClass fun makeFrames() = SyntheticFrames.prepare()
    }

    private fun harness(host: String = "127.0.0.1"): Harness =
        closer.add(Harness.start("${javaClass.simpleName}.${testName.methodName}", host))

    /** The fingerprint of some other laptop's certificate. */
    private val wrongPin: Fingerprint by lazy {
        Fingerprint.of(HeldCertificate.Builder().addSubjectAlternativeName("127.0.0.1").ecdsa256().build().certificate.encoded)
    }

    /**
     * 9.2 case 3, wrong fingerprint: refused before anything is sent.
     * - Pairing with the RIGHT code but a wrong pin gives CertificateMismatch, and the same
     *   single-use code still works afterwards: the request (and its code) never reached the
     *   laptop.
     * - A WebSocket with a valid token but a wrong pin ends with CERTIFICATE_MISMATCH, and the
     *   phone already connected with that token is NOT replaced: the hello never reached the
     *   laptop (it would have answered 4409 to the first connection).
     */
    @Test fun wrongFingerprintIsRefusedBeforeAnythingIsSent() {
        val h = harness()
        val code = h.code
        val mismatch = PairingClient().pair(h.host, h.port, code, E2eDevice.name("A"), wrongPin, null, E2eDevice.userAgent)
        assertEquals(PairResult.CertificateMismatch, mismatch)
        assertTrue("no device was added", h.deviceIds().isEmpty())
        val a = pairOk(h, "A") // the same code: it was never used
        assertEquals(listOf(a.deviceId), h.deviceIds())

        val first = closer.add(ClientHandle())
        val firstRec = Recorder()
        first.connect(h, a.token, firstRec)
        firstRec.awaitWelcome()

        val wrong = closer.add(ClientHandle())
        val wrongRec = Recorder()
        wrong.connect(h, a.token, wrongRec, pin = wrongPin)
        val info = wrongRec.awaitClose()
        assertEquals(CloseFailure.CERTIFICATE_MISMATCH, info.failure)
        assertNull(info.code)
        assertFalse(info.wasWelcomed)
        assertTrue(wrongRec.welcomes.isEmpty())
        assertEquals(CloseAction.CERTIFICATE_CHANGED, CloseAction.of(info))

        hold(700)
        assertTrue("the first connection was not replaced: ${firstRec.closes}", firstRec.closes.isEmpty())
        assertTrue(first.client.isWelcomed)
        first.streamPaced(firstRec, 3)
        val st = h.state()
        assertTrue(st.connected)
        assertEquals(a.deviceId, st.deviceId)
        assertEquals(3, st.frames)

        // The discovery probe refuses the wrong certificate as well (and accepts the right one).
        assertFalse(PinnedTls.probe(h.host, h.port, wrongPin, 1_000))
        assertTrue(PinnedTls.probe(h.host, h.port, h.pin, 1_000))
    }

    /**
     * 9.2 case 3, codes: an expired code (ttl 1 s) and a wrong code are 401 InvalidCode; after
     * 5 wrong codes the laptop answers 429 with a retry time; the right code still works.
     */
    @Test fun expiredAndWrongCodesAreInvalidThenRateLimited() {
        val h = harness()
        val pairing = PairingClient()
        fun pair(code: String) = pairing.pair(h.host, h.port, code, E2eDevice.name("A"), h.pin, null, E2eDevice.userAgent)

        val expiring = h.newCode(1)
        hold(1_300) // the code lives 1 s (real time on the laptop)
        assertEquals(PairResult.InvalidCode, pair(expiring))

        val current = h.newCode()
        val wrong = "wrongCode0123456789_-x"
        assertEquals(22, wrong.length)
        assertTrue(wrong != current)
        assertEquals(PairResult.InvalidCode, pair(wrong))
        assertEquals(PairResult.InvalidCode, pair(expiring)) // the old code was replaced anyway
        assertEquals(PairResult.InvalidCode, pair("x$wrong"))
        assertEquals(PairResult.InvalidCode, pair(wrong.reversed()))
        // That was the 5th wrong code from 127.0.0.1 within 5 minutes.
        val limited = pair(wrong)
        assertTrue("rate limited: $limited", limited is PairResult.RateLimited)
        assertTrue((limited as PairResult.RateLimited).retryAfterS in 1..300)
        assertTrue("no device was added", h.deviceIds().isEmpty())

        val ok = pair(current)
        assertTrue("the right code always works: $ok", ok is PairResult.Success)
        val again = pair(current)
        assertTrue("a code is single use: $again", again is PairResult.RateLimited || again == PairResult.InvalidCode)
        assertEquals(1, h.deviceIds().size)
    }

    /**
     * Port 443: OkHttp leaves the port out of the Host header there, so the client's Origin must
     * leave it out too, or the laptop refuses the WebSocket (brief 4.3). Skipped where this
     * machine doesn't let the harness listen on 443.
     */
    @Test fun originWorksOnPort443() {
        val h = try {
            closer.add(Harness.start("${javaClass.simpleName}.${testName.methodName}", "127.0.0.3", 443))
        } catch (e: AssertionError) {
            assumeTrue("port 443 isn't available to the harness here: ${e.message?.lineSequence()?.firstOrNull()}", false)
            return
        }
        assertEquals(443, h.port)
        val a = pairOk(h, "A")
        val handle = closer.add(ClientHandle())
        val rec = Recorder()
        handle.connect(h, a.token, rec)
        rec.awaitWelcome()
        handle.streamPaced(rec, 2)
        assertEquals(listOf(true, true), rec.acks.toList())
    }

    /**
     * 9.2 case 4: a laptop at 127.0.0.2, which is NOT in its certificate (localhost/127.0.0.1
     * only): the pinned client pairs and streams there. A client with the same pinned trust
     * manager but the ordinary hostname check fails, which proves the test can tell.
     */
    @Test fun pinnedConnectionWorksOnAnAddressOutsideTheCertificate() {
        val h = harness("127.0.0.2")
        assertEquals(ip("127.0.0.2"), h.host)

        val tm = PinnedTrustManager(h.pin)
        val context = SSLContext.getInstance("TLS").apply { init(null, arrayOf(tm), null) }
        val ordinary = OkHttpClient.Builder().proxy(Proxy.NO_PROXY).sslSocketFactory(context.socketFactory, tm).build()
        try {
            ordinary.newCall(Request.Builder().url("https://127.0.0.2:${h.port}/api/info").build()).execute().close()
            fail("the ordinary hostname check should refuse 127.0.0.2")
        } catch (expected: SSLPeerUnverifiedException) {
        } finally {
            ordinary.dispatcher.executorService.shutdown()
            ordinary.connectionPool.evictAll()
        }
        val pinned = PinnedTls.client(h.pin)
        try {
            pinned.newCall(Request.Builder().url("https://127.0.0.2:${h.port}/api/info").build()).execute().use {
                assertEquals(200, it.code)
            }
        } finally {
            pinned.dispatcher.executorService.shutdown()
            pinned.connectionPool.evictAll()
        }

        val a = pairOk(h, "A")
        val handle = closer.add(ClientHandle())
        val rec = Recorder()
        handle.connect(h, a.token, rec)
        rec.awaitWelcome()
        handle.streamPaced(rec, 30)
        assertEquals(30, rec.okAcks)
        val st = h.state()
        assertEquals(30, st.frames)
        assertEquals(a.deviceId, st.deviceId)
        assertTrue(rec.closes.isEmpty())
    }
}
