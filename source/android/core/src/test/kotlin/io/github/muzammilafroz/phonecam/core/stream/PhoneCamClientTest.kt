package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.ManualScheduler
import io.github.muzammilafroz.phonecam.core.TestCerts
import io.github.muzammilafroz.phonecam.core.ip
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.Json
import io.github.muzammilafroz.phonecam.core.protocol.JsonValue
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import io.github.muzammilafroz.phonecam.core.waitUntil
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import io.github.muzammilafroz.phonecam.core.ExecutorScheduler
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.random.Random

class PhoneCamClientTest {
    private val token = "secret-token-for-tests-0123456789abcdefghijk"
    private val pin = TestCerts.pinOf(TestCerts.laptop)
    private val sched = ManualScheduler()
    private lateinit var server: MockWebServer
    private lateinit var client: PhoneCamClient

    private val welcomeJson =
        """{"type":"welcome","laptop":"test-laptop","device_name":"Phone (app)","width":1280,"height":720,"fps":30,"max_in_flight":2}"""

    /** The laptop's end of one WebSocket. */
    class LaptopSide(private val autoAck: Boolean = false, private val answerClose: Boolean = true) : WebSocketListener() {
        @Volatile var ws: WebSocket? = null
        val texts = LinkedBlockingQueue<String>()
        val frames = LinkedBlockingQueue<ByteString>()
        val closeCodes = LinkedBlockingQueue<Int>()
        val failures = LinkedBlockingQueue<Throwable>()
        val received = AtomicInteger()
        val acked = AtomicInteger()

        override fun onOpen(webSocket: WebSocket, response: Response) {
            ws = webSocket
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            texts.add(text)
        }

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            received.incrementAndGet()
            frames.add(bytes)
            if (autoAck) ack()
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            closeCodes.add(code)
            if (answerClose) webSocket.close(1000, null)
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            failures.add(t)
        }

        fun ack(ok: Boolean = true) {
            acked.incrementAndGet()
            ws!!.send(if (ok) """{"type":"ack","ok":true}""" else """{"type":"ack","ok":false,"reason":"bad_frame"}""")
        }

        fun send(text: String) = ws!!.send(text)

        fun nextText(timeoutMs: Long = 5_000): String = texts.poll(timeoutMs, TimeUnit.MILLISECONDS) ?: throw AssertionError("no text from the phone")

        /** Next text that isn't a ping. */
        fun nextNonPing(): String {
            while (true) {
                val t = nextText()
                if (Json.parseObject(t)?.string("type") != "ping") return t
            }
        }

        fun waitOpen() = waitUntil { ws != null }
    }

    class Recorder : PhoneCamClient.Listener {
        val welcomes = CopyOnWriteArrayList<Pair<Long, ServerMessage.Welcome>>()
        val acks = CopyOnWriteArrayList<Pair<Boolean, Long?>>()
        val errors = CopyOnWriteArrayList<String>()
        val closes = CopyOnWriteArrayList<CloseInfo>()
        override fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) { welcomes += generation to welcome }
        override fun onAck(generation: Long, ok: Boolean, rttMs: Long?) { acks += ok to rttMs }
        override fun onServerError(generation: Long, code: String) { errors += code }
        override fun onClosed(info: CloseInfo) { closes += info }
    }

    @Before fun setUp() {
        server = TestCerts.httpsServer(TestCerts.laptop)
        client = PhoneCamClient(sched, sched)
    }

    @After fun tearDown() {
        client.shutdown()
        server.close()
    }

    private fun laptop(autoAck: Boolean = false, answerClose: Boolean = true): LaptopSide =
        LaptopSide(autoAck, answerClose).also { server.enqueue(MockResponse.Builder().webSocketUpgrade(it).build()) }

    private fun connect(rec: Recorder, port: Int = server.port, host: String = "127.0.0.1", pinToUse: Fingerprint = pin): Long =
        client.connect(ip(host), port, pinToUse, token, "Pixel 9 (app)", "PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", rec)

    /** Connects, answers hello with welcome, waits for onWelcome. */
    private fun welcomed(rec: Recorder = Recorder(), side: LaptopSide = laptop(), welcome: String = welcomeJson): Pair<Recorder, LaptopSide> {
        connect(rec)
        side.waitOpen()
        side.nextText() // hello
        side.send(welcome)
        waitUntil(scheduler = sched) { rec.welcomes.isNotEmpty() }
        return rec to side
    }

    @Test fun originHelloAndUserAgent() {
        val side = laptop()
        val rec = Recorder()
        val gen = connect(rec)
        assertEquals(1L, gen)
        side.waitOpen()
        val req = server.takeRequest(5, TimeUnit.SECONDS)!!
        assertEquals(listOf("https://127.0.0.1:${server.port}"), req.headers.values("Origin"))
        assertEquals("127.0.0.1:${server.port}", req.headers["Host"])
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", req.headers["User-Agent"])
        assertEquals("/ws", req.url.encodedPath)
        val hello = Json.parseObject(side.nextText())!!
        assertEquals("hello", hello.string("type"))
        assertEquals(1, hello.number("version")!!.asIntExact())
        assertEquals(token, hello.string("token"))
        val clientObj = hello["client"] as JsonValue.Obj
        assertEquals("Pixel 9 (app)", clientObj.string("name"))
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", clientObj.string("ua"))
    }

    @Test fun originLeavesOutPort443() {
        assertEquals("https://192.168.43.5", PhoneCamClient.originFor(ip("192.168.43.5"), 443))
        assertEquals("https://192.168.43.5:8443", PhoneCamClient.originFor(ip("192.168.43.5"), 8443))
    }

    @Test fun welcomeThenPingAndState() {
        val (rec, side) = welcomed(welcome = """{"type":"welcome","laptop":"L","device_name":"D","width":1920,"height":1080,"fps":24,"max_in_flight":3}""")
        assertEquals(ServerMessage.Welcome("L", "D", VideoFormat(1920, 1080, 24, 3)), rec.welcomes.single().second)
        assertTrue(client.isWelcomed)
        assertEquals(3, client.stats().maxInFlight)
        assertEquals("ping", Json.parseObject(side.nextText())!!.string("type")) // a ping right after welcome
        assertTrue(client.sendState(true, "Back camera"))
        assertEquals("""{"type":"state","state":"live","camera":"Back camera"}""", side.nextNonPing())
        // Pings every 5 s (virtual time).
        sched.advanceBy(5_000)
        assertEquals("ping", Json.parseObject(side.nextText())!!.string("type"))
    }

    @Test fun pongGivesARoundTripTime() {
        val (_, side) = welcomed()
        val ping = Json.parseObject(side.nextText())!!
        sched.advanceBy(42)
        side.send("""{"type":"pong","t":${ping.number("t")!!.asLongExact()}}""")
        waitUntil(scheduler = sched) { client.stats().lastPingRttMs != null }
        assertEquals(42L, client.stats().lastPingRttMs)
    }

    @Test fun nothingCanBeSentBeforeWelcome() {
        val side = laptop()
        val rec = Recorder()
        assertFalse(client.sendFrame(byteArrayOf(1, 2, 3)))
        connect(rec)
        side.waitOpen()
        side.nextText()
        assertFalse(client.sendFrame(byteArrayOf(1, 2, 3)))
        assertFalse(client.sendState(true, "x"))
        assertFalse(client.canSendFrameNow())
        assertFalse(client.isWelcomed)
    }

    @Test fun windowNeverExceedsMaxInFlightAndNewestFrameWins() {
        val (rec, side) = welcomed()
        assertTrue(client.canSendFrameNow())
        assertTrue(client.sendFrame(byteArrayOf(1)))
        assertTrue(client.sendFrame(byteArrayOf(2)))
        assertFalse(client.canSendFrameNow())
        assertTrue(client.sendFrame(byteArrayOf(3))) // waits
        assertTrue(client.sendFrame(byteArrayOf(4))) // replaces 3
        assertEquals(1, side.frames.poll(5, TimeUnit.SECONDS)!![0].toInt())
        assertEquals(2, side.frames.poll(5, TimeUnit.SECONDS)!![0].toInt())
        assertNull(side.frames.poll(200, TimeUnit.MILLISECONDS)) // window full: nothing more
        sched.advanceBy(30)
        side.ack()
        assertEquals(4, side.frames.poll(5, TimeUnit.SECONDS)!![0].toInt()) // the newest one
        waitUntil(scheduler = sched) { rec.acks.size == 1 }
        assertEquals(true to 30L, rec.acks[0])
        val stats = client.stats()
        assertEquals(3, stats.framesSent)
        assertEquals(1, stats.framesDroppedWhileWaiting)
        assertEquals(2, stats.inFlight)
        side.ack(ok = false)
        waitUntil(scheduler = sched) { rec.acks.size == 2 }
        assertEquals(false, rec.acks[1].first)
        assertEquals(1, client.stats().framesRejected)
    }

    @Test fun manyFramesWithRandomAckDelaysStayInsideTheWindow() {
        val side = LaptopSide()
        server.enqueue(MockResponse.Builder().webSocketUpgrade(side).build())
        val rec = Recorder()
        welcomed(rec, side)
        val violations = AtomicInteger()
        val acker = Thread {
            val rnd = Random(7)
            var done = 0
            while (done < 200) {
                val f = side.frames.poll(5, TimeUnit.SECONDS) ?: break
                if (side.received.get() - side.acked.get() > 2) violations.incrementAndGet()
                Thread.sleep(rnd.nextLong(0, 4))
                side.ack()
                done++
                if (f.size != 1000) violations.incrementAndGet()
            }
        }
        acker.start()
        var accepted = 0
        val frame = ByteArray(1000)
        val deadline = System.nanoTime() + 20_000_000_000L
        while (side.received.get() < 200 && System.nanoTime() < deadline) {
            sched.runPending()
            if (client.sendFrame(frame)) accepted++
            Thread.sleep(1)
        }
        acker.join(10_000)
        assertTrue("received ${side.received.get()}", side.received.get() >= 200)
        assertEquals(0, violations.get())
        assertTrue(client.stats().inFlight <= 2)
    }

    @Test fun framesAreCheckedForSize() {
        welcomed()
        assertFalse(client.sendFrame(ByteArray(0)))
        val before = client.jpegQuality
        assertEquals(75, before)
        assertFalse(client.sendFrame(ByteArray(PhoneCamClient.MAX_FRAME_BYTES + 1)))
        assertEquals(45, client.jpegQuality) // a too-big frame drops the quality to the minimum
        assertTrue(client.sendFrame(ByteArray(10), length = 5))
        client.qualityPreset = QualityPreset.SAVER
        assertEquals(QualityPreset.SAVER, client.qualityPreset)
    }

    @Test fun revokedCloseIsReportedWithItsMessage() {
        val (rec, side) = welcomed()
        side.send("""{"type":"revoked"}""")
        side.ws!!.close(4403, "revoked")
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        val info = rec.closes.single()
        assertEquals(4403, info.code)
        assertTrue(info.sawRevoked)
        assertTrue(info.wasWelcomed)
        assertEquals(1L, info.generation)
        assertNull(info.failure)
        assertFalse(client.isWelcomed)
    }

    @Test fun busyErrorAndCode() {
        val side = laptop()
        val rec = Recorder()
        connect(rec)
        side.waitOpen()
        side.nextText()
        side.send("""{"type":"error","code":"busy"}""")
        side.ws!!.close(4423, "busy")
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(listOf("busy"), rec.errors)
        assertEquals(4423, rec.closes.single().code)
        assertEquals("busy", rec.closes.single().sawErrorCode)
        assertFalse(rec.closes.single().wasWelcomed)
    }

    @Test fun byeAndGoingAway() {
        val (rec, side) = welcomed()
        side.send("""{"type":"bye"}""")
        side.ws!!.close(1001, "PhoneCam is closing")
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(1001, rec.closes.single().code)
        assertTrue(rec.closes.single().sawBye)
        assertEquals("PhoneCam is closing", rec.closes.single().reason)
    }

    @Test fun replacedAndUnknownMessages() {
        val (rec, side) = welcomed()
        side.send("""{"type":"something_new","x":[1,2]}""")
        side.send("not json at all")
        side.send("""{"type":"replaced"}""")
        side.ws!!.close(4409, "replaced by a newer session")
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(4409, rec.closes.single().code)
        assertTrue(rec.closes.single().sawReplaced)
    }

    @Test fun queuedEventsOfAnOlderConnectionAreDropped() {
        val first = laptop()
        val second = laptop()
        val recA = Recorder()
        val recB = Recorder()
        val (_, _) = welcomed(recA, first)
        // The laptop tells connection A it was replaced. The client reads it on its network
        // thread and queues onClosed for the scheduler...
        first.send("""{"type":"replaced"}""")
        first.ws!!.close(4409, "replaced")
        waitUntil { !client.isWelcomed } // read and processed, callback still queued
        // ...but before the scheduler runs it, the app connects again (B).
        val genB = connect(recB)
        sched.runPending()
        assertEquals("a 4409 for an old connection must never reach the app", emptyList<CloseInfo>(), recA.closes)
        second.waitOpen()
        second.nextText()
        second.send(welcomeJson)
        waitUntil(scheduler = sched) { recB.welcomes.isNotEmpty() }
        assertEquals(genB, recB.welcomes.single().first)
        assertEquals(emptyList<CloseInfo>(), recB.closes)
    }

    @Test fun lateMessagesOnAnOldSocketAreIgnored() {
        val first = laptop()
        val second = laptop()
        val recA = Recorder()
        val recB = Recorder()
        val genA = connect(recA)
        first.waitOpen()
        first.nextText()
        first.send(welcomeJson)
        waitUntil(scheduler = sched) { recA.welcomes.isNotEmpty() }
        val genB = connect(recB) // replaces A
        assertEquals(genA + 1, genB)
        assertEquals(1000, first.closeCodes.poll(5, TimeUnit.SECONDS)) // A closed normally by us
        second.waitOpen()
        second.nextText()
        first.ws!!.send("""{"type":"replaced"}""")
        first.ws!!.close(4409, "replaced")
        second.send(welcomeJson)
        waitUntil(scheduler = sched) { recB.welcomes.isNotEmpty() }
        Thread.sleep(200)
        sched.runPending()
        assertEquals(emptyList<CloseInfo>(), recA.closes)
        assertEquals(emptyList<CloseInfo>(), recB.closes)
        assertEquals(genB, recB.welcomes.single().first)
        assertTrue(client.isWelcomed)
        assertEquals(genB, client.generation)
    }

    @Test fun closeIsNormalAndSilent() {
        val (rec, side) = welcomed()
        client.close()
        assertEquals(1000, side.closeCodes.poll(5, TimeUnit.SECONDS))
        Thread.sleep(100)
        sched.runPending()
        assertEquals(emptyList<CloseInfo>(), rec.closes)
        assertFalse(client.isWelcomed)
        assertFalse(client.sendFrame(byteArrayOf(1)))
        client.close() // twice is harmless
    }

    @Test fun shutdownIsQuickWhenTheLaptopAnswersTheClose() {
        val (rec, side) = welcomed()
        val start = System.nanoTime()
        client.shutdown()
        val ms = (System.nanoTime() - start) / 1_000_000
        assertEquals(1000, side.closeCodes.poll(5, TimeUnit.SECONDS))
        assertEquals(0, client.liveSocketCount())
        assertTrue("took $ms ms", ms < PhoneCamClient.SHUTDOWN_GRACE_MS)
        sched.runPending()
        assertEquals(emptyList<CloseInfo>(), rec.closes)
    }

    /** Remembers the raw sockets it creates, to check they are really closed. */
    private class CapturingFactory : javax.net.SocketFactory() {
        val sockets = CopyOnWriteArrayList<java.net.Socket>()
        private val d = javax.net.SocketFactory.getDefault()
        override fun createSocket(): java.net.Socket = d.createSocket().also { sockets += it }
        override fun createSocket(h: String?, p: Int) = d.createSocket(h, p).also { sockets += it }
        override fun createSocket(h: String?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp).also { sockets += it }
        override fun createSocket(h: InetAddress?, p: Int) = d.createSocket(h, p).also { sockets += it }
        override fun createSocket(h: InetAddress?, p: Int, a: InetAddress?, lp: Int) = d.createSocket(h, p, a, lp).also { sockets += it }
    }

    /** Like [welcomed], through [factory]. */
    private fun welcomedVia(factory: javax.net.SocketFactory, side: LaptopSide): Recorder {
        val rec = Recorder()
        client.connect(ip("127.0.0.1"), server.port, pin, token, "Pixel 9 (app)", "PhoneCam-Android/1.0.0 (Android 16; Pixel 9)", rec, factory)
        side.waitOpen()
        side.nextText() // hello
        side.send(welcomeJson)
        waitUntil(scheduler = sched) { rec.welcomes.isNotEmpty() }
        return rec
    }

    @Test fun shutdownCancelsASocketTheLaptopNeverCloses() {
        val side = laptop(answerClose = false)
        val factory = CapturingFactory()
        val rec = welcomedVia(factory, side)
        val start = System.nanoTime()
        client.shutdown(closeGraceMs = 200)
        val ms = (System.nanoTime() - start) / 1_000_000
        assertTrue("returned after $ms ms", ms in 150..1_500)
        assertEquals("the close frame went out first", 1000, side.closeCodes.poll(5, TimeUnit.SECONDS))
        assertEquals(0, client.liveSocketCount())
        // Closed by shutdown, long before OkHttp's own close timeout would have done it.
        assertTrue(PinnedTls.WEBSOCKET_CLOSE_TIMEOUT_MS >= 2_000L)
        waitUntil(1_000) { factory.sockets.isNotEmpty() && factory.sockets.all { it.isClosed } }
        sched.runPending()
        assertEquals(emptyList<CloseInfo>(), rec.closes)
        side.ws?.close(1000, null) // let the mock laptop shut down (its end never answered)
    }

    @Test fun aSocketClosedEarlierIsAlsoCancelledByShutdown() {
        // Disconnect (close) first, then stop the service (shutdown) a little later.
        val side = laptop(answerClose = false)
        val factory = CapturingFactory()
        welcomedVia(factory, side)
        client.close()
        assertEquals(1000, side.closeCodes.poll(5, TimeUnit.SECONDS))
        assertEquals("still waiting for the laptop's answer", 1, client.liveSocketCount())
        assertFalse(factory.sockets.single().isClosed)
        client.shutdown(closeGraceMs = 100)
        assertEquals(0, client.liveSocketCount())
        waitUntil(1_000) { factory.sockets.single().isClosed }
        side.ws?.close(1000, null)
    }

    @Test fun welcomeTimeout() {
        val side = laptop()
        val rec = Recorder()
        connect(rec)
        side.waitOpen()
        side.nextText() // hello, but no welcome
        sched.advanceBy(9_999)
        assertEquals(emptyList<CloseInfo>(), rec.closes)
        sched.advanceBy(2)
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(CloseFailure.WELCOME_TIMEOUT, rec.closes.single().failure)
        assertNull(rec.closes.single().code)
    }

    @Test fun silenceMeansADeadConnection() {
        val (rec, _) = welcomed()
        repeat(14) {
            sched.advanceBy(1_000)
            assertEquals(emptyList<CloseInfo>(), rec.closes)
        }
        repeat(3) { sched.advanceBy(1_000) }
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(CloseFailure.SILENCE, rec.closes.single().failure)
        assertTrue(rec.closes.single().wasWelcomed)
    }

    @Test fun messagesKeepTheConnectionAlive() {
        val (rec, side) = welcomed()
        repeat(40) {
            sched.advanceBy(1_000)
            side.send("""{"type":"pong","t":1}""")
            Thread.sleep(20) // let the client read it (its clock is virtual, the socket is real)
        }
        sched.runPending()
        assertEquals(emptyList<CloseInfo>(), rec.closes)
    }

    @Test fun connectTimeout() {
        // A TCP listener that never answers the TLS handshake.
        ServerSocket(0, 5, InetAddress.getByName("127.0.0.1")).use { silent ->
            val rec = Recorder()
            connect(rec, port = silent.localPort)
            Thread.sleep(100)
            sched.advanceBy(8_001)
            waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
            assertEquals(CloseFailure.CONNECT_TIMEOUT, rec.closes.single().failure)
        }
    }

    @Test fun wrongCertificateIsReportedAndNoHelloIsSent() {
        val side = laptop()
        val rec = Recorder()
        connect(rec, pinToUse = TestCerts.pinOf(TestCerts.other))
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(CloseFailure.CERTIFICATE_MISMATCH, rec.closes.single().failure)
        assertNull(side.texts.poll(200, TimeUnit.MILLISECONDS))
        assertEquals(0, server.requestCount)
    }

    @Test fun refusedUpgradeHasTheHttpStatus() {
        server.enqueue(MockResponse.Builder().code(403).body("Forbidden.\n").build())
        val rec = Recorder()
        connect(rec)
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(CloseFailure.HTTP_REFUSED, rec.closes.single().failure)
        assertEquals(403, rec.closes.single().httpStatus)
    }

    @Test fun closedPortIsANetworkFailure() {
        val port = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { it.localPort }
        val rec = Recorder()
        connect(rec, port = port)
        waitUntil(scheduler = sched) { rec.closes.isNotEmpty() }
        assertEquals(CloseFailure.NETWORK, rec.closes.single().failure)
    }

    @Test fun worksOnAnAddressThatIsNotInTheCertificate() {
        TestCerts.httpsServer(TestCerts.laptop, "127.0.0.2").use { s2 ->
            val side = LaptopSide()
            s2.enqueue(MockResponse.Builder().webSocketUpgrade(side).build())
            val rec = Recorder()
            connect(rec, port = s2.port, host = "127.0.0.2")
            side.waitOpen()
            assertEquals("hello", Json.parseObject(side.nextText())!!.string("type"))
            assertEquals(listOf("https://127.0.0.2:${s2.port}"), s2.takeRequest(5, TimeUnit.SECONDS)!!.headers.values("Origin"))
            side.send(welcomeJson)
            waitUntil(scheduler = sched) { rec.welcomes.isNotEmpty() }
        }
    }

    @Test fun nonAsciiUserAgentIsMadeSafeForTheHeader() {
        val side = laptop()
        client.connect(ip("127.0.0.1"), server.port, pin, token, "Caf\u00e9 (app)", "PhoneCam-Android/1.0.0 (Android 16; Caf\u00e9)", Recorder())
        side.waitOpen()
        assertEquals("PhoneCam-Android/1.0.0 (Android 16; Caf?)", server.takeRequest(5, TimeUnit.SECONDS)!!.headers["User-Agent"])
        val hello = Json.parseObject(side.nextText())!!
        assertEquals("Caf\u00e9 (app)", (hello["client"] as JsonValue.Obj).string("name")) // JSON keeps Unicode
    }

    @Test fun listenerRunsOnTheSchedulerThread() {
        val exec = Executors.newSingleThreadScheduledExecutor { r -> Thread(r, "phonecam-test-scheduler") }
        val real = PhoneCamClient(ExecutorScheduler(exec))
        try {
            val side = laptop()
            val threads = CopyOnWriteArrayList<String>()
            val rec = object : PhoneCamClient.Listener {
                override fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) { threads += Thread.currentThread().name }
                override fun onAck(generation: Long, ok: Boolean, rttMs: Long?) { threads += Thread.currentThread().name }
            }
            real.connect(ip("127.0.0.1"), server.port, pin, token, "n", "ua", rec)
            side.waitOpen()
            side.nextText()
            side.send(welcomeJson)
            waitUntil { real.isWelcomed }
            assertTrue(real.sendFrame(byteArrayOf(9)))
            side.frames.poll(5, TimeUnit.SECONDS)
            side.ack()
            waitUntil { threads.size == 2 }
            assertEquals(listOf("phonecam-test-scheduler", "phonecam-test-scheduler"), threads)
        } finally {
            real.shutdown()
            exec.shutdownNow()
        }
    }

    @Test fun statsCountAcksPerSecond() {
        val (rec, side) = welcomed()
        repeat(10) {
            sched.advanceBy(100)
            assertTrue(client.sendFrame(byteArrayOf(it.toByte())))
            side.frames.poll(5, TimeUnit.SECONDS)
            side.ack()
            waitUntil(scheduler = sched) { rec.acks.size == it + 1 }
        }
        val s = client.stats()
        assertEquals(10, s.framesAcked)
        assertTrue("fps ${s.ackedFps}", s.ackedFps > 4.0)
        assertEquals(0.0, s.averageAckMs!!, 0.0) // acks arrive within the same virtual millisecond
        assertEquals(75, s.jpegQuality)
    }
}
