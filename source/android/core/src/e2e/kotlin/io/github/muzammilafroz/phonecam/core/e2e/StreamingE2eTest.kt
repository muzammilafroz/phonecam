package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.control.Effect
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.Json
import io.github.muzammilafroz.phonecam.core.protocol.JsonValue
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.stream.PhoneCamClient
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.BeforeClass
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestName
import org.junit.rules.Timeout
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit
import kotlin.math.ceil

/** Brief 9.2: streaming, flow control, ping/pong, live/paused, Origin and hello. */
class StreamingE2eTest {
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

    /**
     * 9.2 case 1: pair, connect and stream 150 different 1280x720 JPEGs as fast as the window
     * allows: every frame acked ok, never more than max_in_flight unacknowledged, throughput
     * (wire_fps) and ack latency recorded (the E2E-METRICS line). Then a burst faster than the laptop (the client
     * itself must hold frames back) and one bad frame.
     */
    @Test fun pairConnectAndStream150FramesWithinTheWindow() {
        val frames = SyntheticFrames.streaming
        val h = harness()
        val paired = pairOk(h, "A")
        assertEquals("test-laptop", paired.laptop)
        assertEquals(E2eDevice.name("A"), paired.deviceName)
        assertTrue(paired.deviceId.isNotEmpty())
        assertEquals(listOf(paired.deviceId), h.deviceIds())

        val handle = closer.add(ClientHandle())
        val client = handle.client
        val rec = Recorder()
        handle.connect(h, paired.token, rec)
        val welcome = rec.awaitWelcome()
        // Origin handling (indirectly): the laptop accepted the upgrade, which it refuses (403)
        // without exactly one Origin equal to https://<Host>.
        assertEquals("test-laptop", welcome.laptop)
        assertEquals(E2eDevice.name("A"), welcome.deviceName)
        assertEquals(VideoFormat(1280, 720, 30, 2), welcome.format)
        val max = welcome.format.maxInFlight
        assertTrue(h.state().connected)

        // In flight = frames on the wire minus acks received, from the client's counters (one
        // consistent snapshot under its lock), sampled right after every send and every ack.
        var maxSeen = 0
        val sampleLock = Any()
        fun sample() {
            val s = client.stats()
            val onWire = (s.framesSent - s.framesAcked - s.framesRejected).toInt()
            synchronized(sampleLock) { maxSeen = maxOf(maxSeen, onWire, s.inFlight) }
        }
        val ackSignal = Semaphore(0)
        rec.onAckHook = {
            sample()
            ackSignal.release()
        }

        // Phase 1: like the encoder, offer a frame whenever the window has room.
        val t0 = System.nanoTime()
        for (i in frames.indices) {
            while (!client.canSendFrameNow()) ackSignal.tryAcquire(5, TimeUnit.MILLISECONDS)
            assertTrue("frame $i was accepted", client.sendFrame(frames[i]))
            sample()
        }
        waitUntil({ "150 acks (got ${rec.acks.size}; closes ${rec.closes})" }) { rec.acks.size >= frames.size }
        val seconds = (System.nanoTime() - t0) / 1e9
        assertEquals("every frame acked ok", List(frames.size) { true }, rec.acks.toList())
        var s = client.stats()
        assertEquals(150L, s.framesSent)
        assertEquals(150L, s.framesAcked)
        assertEquals(0L, s.framesRejected)
        assertEquals(0L, s.framesDroppedWhileWaiting)
        assertTrue("never more than $max unacknowledged (saw $maxSeen)", maxSeen <= max)
        assertTrue("the window was used (saw $maxSeen in flight)", maxSeen >= 1)
        val laptop = h.state()
        assertEquals("the laptop decoded every frame", 150, laptop.frames)
        assertEquals(0, laptop.dropped)
        assertEquals(paired.deviceId, laptop.deviceId)

        val rtts = rec.rtts.sorted()
        assertEquals(150, rtts.size)
        val p95 = rtts[(ceil(rtts.size * 0.95).toInt() - 1).coerceIn(0, rtts.size - 1)]
        val phase1MaxSeen = maxSeen
        Metrics.report(
            listOf(
                "frames" to frames.size,
                // Throughput of the client + network + real server only: the frames were encoded
                // before t0 and there is no 30 fps camera cap, so this is not the app's frame rate.
                "wire_fps" to frames.size / seconds,
                "encode" to "excluded",
                "cap" to "none",
                "ack_avg_ms" to rtts.average(),
                "ack_p95_ms" to p95,
                "max_in_flight_seen" to phase1MaxSeen,
                "max_in_flight" to max,
                "avg_frame_kb" to frames.sumOf { it.size } / frames.size / 1024.0,
            ),
        )

        // Phase 2: a burst of 60 frames offered back to back (a camera faster than the laptop):
        // the client must keep the window itself, dropping all but the newest waiting frame.
        val burst = 60
        repeat(burst) {
            assertTrue(client.sendFrame(frames[it]))
            sample()
        }
        waitUntil({ "the burst to settle (${client.stats()})" }) {
            val st = client.stats()
            st.framesSent + st.framesDroppedWhileWaiting == 150L + burst && st.inFlight == 0
        }
        s = client.stats()
        assertTrue("never more than $max unacknowledged in the burst (saw $maxSeen)", maxSeen <= max)
        assertTrue("the burst was held back by the window", s.framesDroppedWhileWaiting > 0)
        assertEquals("every frame sent was acked ok", s.framesSent, s.framesAcked)
        waitUntil({ "acks for the burst (${rec.acks.size} of ${s.framesSent})" }) { rec.acks.size.toLong() >= s.framesSent }
        assertEquals("acks for every frame sent", s.framesSent, rec.acks.size.toLong())
        assertEquals(s.framesSent.toInt(), h.state().frames)

        // A frame the laptop can't decode is acked bad_frame and counted, not fatal.
        val bad = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0xFF.toByte(), 0xE0.toByte()) + ByteArray(64) { 7 }
        assertTrue(client.sendFrame(bad))
        waitUntil({ "the bad frame's ack (${client.stats()})" }) { client.stats().framesRejected >= 1L }
        assertEquals(1L, client.stats().framesRejected)
        assertFalse(rec.acks.last())
        assertEquals(1, h.state().dropped)
        assertTrue("still connected", client.isWelcomed)
        assertTrue(rec.closes.isEmpty())
    }

    /**
     * The window seen ON THE WIRE (not through the client's own counters): a relay in front of
     * the real laptop holds the laptop's acks back while the encoder offers 31 frames. Exactly
     * max_in_flight frames leave the phone; each released ack lets exactly one more (the newest
     * waiting frame) go; with all acks released the client is idle again.
     */
    @Test fun theWindowHoldsOnTheWire() {
        val h = harness()
        val a = pairOk(h, "A")
        val relay = closer.add(RecordingRelay(h))
        val handle = closer.add(ClientHandle())
        val client = handle.client
        val rec = Recorder()
        client.connect(h.host, relay.port, relay.pin, a.token, E2eDevice.name("A"), E2eDevice.userAgent, rec)
        val max = rec.awaitWelcome().format.maxInFlight
        assertEquals(2, max)

        relay.holdAcks()
        val frames = SyntheticFrames.small
        repeat(30) {
            assertTrue(client.sendFrame(frames[it % frames.size]))
            hold(5)
        }
        // At least max frames must arrive; then any extra one (a leaking window) has 300 ms to
        // show up, and the exact counts below report how many really left the phone.
        waitUntil({ "the laptop to ack the frames that left the phone (${relay.phoneBinaryCount.get()} on the wire, ${relay.heldAckCount} acks held)" }) {
            relay.heldAckCount >= max
        }
        hold(300)
        assertEquals("only max_in_flight frames on the wire", max.toLong(), relay.phoneBinaryCount.get())
        assertEquals("acks held back", max, relay.heldAckCount)
        assertTrue(rec.acks.isEmpty())
        assertFalse(client.canSendFrameNow())

        // A fresh newest frame (a waiting frame older than 1 s would be dropped as stale), then
        // one slot frees: that newest frame goes, nothing else.
        assertTrue(client.sendFrame(frames[1]))
        relay.releaseAcks(1)
        waitUntil({ "one more frame (${relay.phoneBinaryCount.get()} on the wire)" }) { relay.phoneBinaryCount.get() >= max + 1L }
        hold(300)
        assertEquals("one released ack lets exactly one frame go", max + 1L, relay.phoneBinaryCount.get())
        var s = client.stats()
        assertEquals(3L, s.framesSent)
        assertEquals("all other offered frames were dropped while waiting", 28L, s.framesDroppedWhileWaiting)

        relay.releaseAcks()
        waitUntil({ "all acks (got ${rec.acks.size}; ${client.stats()})" }) { rec.acks.size >= 3 }
        assertEquals(3, rec.acks.size)
        s = client.stats()
        assertEquals(0, s.inFlight)
        assertEquals(3L, s.framesAcked)
        assertTrue(client.canSendFrameNow())
        assertEquals(3, h.state().frames)
        assertTrue(rec.closes.isEmpty())
    }

    /**
     * The client's frame size limit is the laptop's: a JPEG of exactly 4 MiB is sent and
     * decoded; one byte more is refused by the client itself (never sent; the quality drops).
     */
    @Test fun frameSizeLimitMatchesTheLaptop() {
        val h = harness()
        val a = pairOk(h, "A")
        val handle = closer.add(ClientHandle())
        val rec = Recorder()
        handle.connect(h, a.token, rec)
        rec.awaitWelcome()
        // A real JPEG padded after its end marker (decoders ignore trailing bytes).
        val jpeg = SyntheticFrames.small[0]
        val max = PhoneCamClient.MAX_FRAME_BYTES
        assertEquals(4 * 1024 * 1024, max)
        val biggest = jpeg.copyOf(max)
        assertTrue(handle.client.sendFrame(biggest))
        waitUntil({ "the 4 MiB frame's ack (closes ${rec.closes})" }) { rec.acks.size >= 1 }
        assertEquals("a 4 MiB JPEG is accepted", listOf(true), rec.acks.toList())
        assertEquals(1, h.state().frames)

        assertEquals(75, handle.client.jpegQuality) // the default preset (BALANCED)
        val tooBig = jpeg.copyOf(max + 1)
        assertFalse("one byte more is refused by the client", handle.client.sendFrame(tooBig))
        assertEquals("and the quality drops to the minimum", 45, handle.client.jpegQuality)
        assertEquals(1L, handle.client.stats().framesSent)
        handle.streamPaced(rec, 2)
        assertEquals(listOf(true, true, true), rec.acks.toList())
        assertEquals(3, h.state().frames)
        assertTrue(rec.closes.isEmpty())
    }

    /**
     * 9.2 case 2: ping/pong keeps the connection alive (with a 1.5 s silence limit and pings
     * every 250 ms, missing pongs would end it), and live/paused/camera label reach the laptop
     * through the StreamController (pause unbinds the camera and sends paused; resume binds it
     * and sends live; a camera switch sends the new label).
     */
    @Test fun pingPongAndLivePausedStateReachTheLaptop() {
        val h = harness()
        val a = pairOk(h, "A")
        val handle = closer.add(
            ClientHandle(PhoneCamClient.Timeouts(pingIntervalMs = 250, silenceMs = 1_500, watchdogIntervalMs = 100)),
        )
        val rec = Recorder()
        handle.connect(h, a.token, rec)
        rec.awaitWelcome()
        waitUntil("a pong") { handle.client.stats().lastPingRttMs != null }
        val rtt = handle.client.stats().lastPingRttMs!!
        assertTrue("ping round trip $rtt ms", rtt in 0..1_000)
        hold(3_200) // more than twice the silence limit, with no frames at all
        assertTrue("pongs kept the connection alive: ${rec.closes}", rec.closes.isEmpty() && handle.client.isWelcomed)
        handle.close()

        val sim = closer.add(ServiceSim("A", h.host, h.port, h.pin, a.token))
        sim.start()
        sim.awaitStatus(Status.STREAMING)
        // The first frame may overtake the `live` state message: wait for both.
        var st = h.awaitState("live and streaming") { it.connected && it.streaming && it.cameraLabel == "Back camera" }
        assertFalse(st.paused)

        sim.pause()
        sim.awaitStatus(Status.USER_PAUSED)
        assertFalse("pause releases the camera", sim.cameraBound)
        st = h.awaitState("paused") { it.paused }
        assertTrue(st.connected)
        h.awaitState("not streaming while paused") { !it.streaming }

        sim.resume()
        sim.awaitStatus(Status.STREAMING)
        assertTrue(sim.cameraBound)
        h.awaitState("live again") { !it.paused && it.streaming }

        sim.switchCamera("Front camera")
        h.awaitState("the new camera label") { it.cameraLabel == "Front camera" && !it.paused }
        val states = sim.effects.filterIsInstance<Effect.SendState>().map { it.live to it.cameraLabel }
        assertEquals(
            listOf(true to "Back camera", false to "Back camera", true to "Back camera", true to "Front camera"),
            states.dropWhile { !it.first }, // a paused state may come first, before the camera opened
        )
        assertEquals("one connection throughout", 1, sim.connects.size)
        assertTrue(sim.closes.isEmpty())
    }

    /**
     * The hello the client really sends carries client.name and client.ua (seen by a recording
     * relay in front of the real server, which welcomes it), the upgrade carries the right
     * Origin and User-Agent, and the laptop refuses a WebSocket with a wrong or missing Origin
     * (so the accepted connections above prove the client's Origin handling).
     */
    @Test fun helloCarriesClientNameAndUserAgentAndOriginIsChecked() {
        val h = harness()
        val a = pairOk(h, "A")
        val relay = closer.add(RecordingRelay(h))
        val handle = closer.add(ClientHandle())
        val rec = Recorder()
        handle.client.connect(h.host, relay.port, relay.pin, a.token, E2eDevice.name("A"), E2eDevice.userAgent, rec)
        rec.awaitWelcome()
        val upgrade = relay.takeUpgradeRequest()
        assertEquals(listOf("https://127.0.0.1:${relay.port}"), upgrade.headers.values("Origin"))
        assertEquals(E2eDevice.userAgent, upgrade.headers["User-Agent"])

        val hello = Json.parseObject(relay.phoneTexts.poll(5, TimeUnit.SECONDS) ?: error("no hello"))!!
        assertEquals("hello", hello.string("type"))
        assertEquals(1, hello.number("version")?.asIntExact())
        assertTrue("the token is the paired one", hello.string("token") == a.token)
        val clientInfo = hello["client"] as JsonValue.Obj
        assertEquals(E2eDevice.name("A"), clientInfo.string("name"))
        assertEquals(E2eDevice.userAgent, clientInfo.string("ua"))
        assertTrue(E2eDevice.userAgent.startsWith("PhoneCam-Android/"))
        handle.streamPaced(rec, 3)
        assertEquals(listOf(true, true, true), rec.acks.toList())

        // Origin: the laptop refuses a wrong one and a missing one with HTTP 403.
        val http = PinnedTls.client(h.pin)
        try {
            for (origin in listOf("https://127.0.0.9:${h.port}", null)) {
                val failures = LinkedBlockingQueue<Int>()
                val req = Request.Builder().url("https://${h.host}:${h.port}/ws")
                    .apply { if (origin != null) header("Origin", origin) }
                    .build()
                http.newWebSocket(req, object : WebSocketListener() {
                    override fun onOpen(webSocket: WebSocket, response: Response) {
                        failures.add(101)
                        webSocket.cancel()
                    }

                    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                        failures.add(response?.code ?: -1)
                    }
                })
                assertEquals("Origin $origin", 403, failures.poll(5, TimeUnit.SECONDS))
            }
        } finally {
            http.dispatcher.executorService.shutdown()
            http.connectionPool.evictAll()
        }
        // The client's own Origin builder: OkHttp leaves the port out of Host only for 443.
        assertEquals("https://127.0.0.1:8443", PhoneCamClient.originFor(ip("127.0.0.1"), 8443))
        assertEquals("https://127.0.0.1", PhoneCamClient.originFor(ip("127.0.0.1"), 443))
        assertNull(rec.closes.firstOrNull())
        assertNotNull(handle.client.welcome)
        assertTrue(rec.closes.none { it.failure == CloseFailure.HTTP_REFUSED })
    }
}
