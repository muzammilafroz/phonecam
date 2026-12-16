package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.ExecutorScheduler
import io.github.muzammilafroz.phonecam.core.net.AddressCheck
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.LocalInterface
import io.github.muzammilafroz.phonecam.core.net.TestAddressPolicy
import io.github.muzammilafroz.phonecam.core.pairing.DeviceName
import io.github.muzammilafroz.phonecam.core.pairing.PairResult
import io.github.muzammilafroz.phonecam.core.pairing.PairingClient
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.stream.PhoneCamClient
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import java.awt.Color
import java.awt.GradientPaint
import java.awt.image.BufferedImage
import java.awt.image.DataBufferInt
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.stream.IntStream
import javax.imageio.IIOImage
import javax.imageio.ImageIO
import javax.imageio.ImageWriteParam
import javax.imageio.stream.MemoryCacheImageOutputStream
import kotlin.random.Random

fun ip(text: String): Ipv4 = Ipv4.parse(text) ?: error("bad test address $text")

/** 127.0.0.[from]..127.0.0.[to]: the candidate lists of brief 9.2. */
fun loopbackRange(from: Int, to: Int): List<Ipv4> = (from..to).map { ip("127.0.0.$it") }

/** The test address policy (127/8 allowed) on a phone whose only interface is loopback. */
object E2ePolicy {
    val policy = TestAddressPolicy()
    val interfaces = listOf(LocalInterface("lo", ip("127.0.0.1"), 8, isLoopback = true))

    fun allows(host: Ipv4): Boolean = policy.check(host, interfaces) is AddressCheck.Allowed
}

/** What the app would send: "<name> (app)" and its user agent (synthetic values). */
object E2eDevice {
    fun name(label: String): String = DeviceName.forLaptop(null, "E2E", "Phone $label")
    val userAgent: String = DeviceName.userAgent("0.0.0-e2e", "16", "E2E Phone")
}

/**
 * Polls [condition] until true or [timeoutMs] passes (real time), then fails with [what].
 * Short polls, no long sleeps.
 */
fun waitUntil(what: String, timeoutMs: Long = 8_000, condition: () -> Boolean) = waitUntil({ what }, timeoutMs, condition)

/**
 * The same, with a failure message built only when the wait times out, so a message that
 * shows changing state (a status, the closes so far, a count) shows it as it was at the
 * timeout, not as it was when the wait began.
 */
fun waitUntil(what: () -> String, timeoutMs: Long = 8_000, condition: () -> Boolean) {
    val deadline = System.nanoTime() + timeoutMs * 1_000_000
    while (!condition()) {
        if (System.nanoTime() > deadline) throw AssertionError("not within $timeoutMs ms: ${what()}")
        Thread.sleep(10)
    }
}

/**
 * The one element of a list that must hold exactly one, e.g. `sim.closes.onlyOne("closes")`:
 * otherwise fails with the whole list (instead of `single()`'s bare "List has more than one
 * element"). Takes a snapshot first, so the size checked is the list returned from.
 */
fun <T> List<T>.onlyOne(what: String): T {
    val all = toList()
    assertEquals("exactly one of $what: $all", 1, all.size)
    return all[0]
}

/** Real-time pause for protocol windows (e.g. "nothing else happens for 1 s"). */
fun hold(ms: Long) = Thread.sleep(ms)

/** Pairs with the harness's current code, pinned to its certificate; fails unless it works. */
fun pairOk(h: Harness, label: String, host: Ipv4 = h.host, pin: Fingerprint = h.pin): PairResult.Success {
    val result = PairingClient().pair(host, h.port, h.code, E2eDevice.name(label), pin, null, E2eDevice.userAgent)
    assertTrue("pairing $label should succeed, got $result", result is PairResult.Success)
    return result as PairResult.Success
}

/** Records every callback of one [PhoneCamClient] connection (callbacks run on its scheduler). */
class Recorder : PhoneCamClient.Listener {
    val welcomes = CopyOnWriteArrayList<ServerMessage.Welcome>()
    val acks = CopyOnWriteArrayList<Boolean>()
    val rtts = CopyOnWriteArrayList<Long>()
    val errors = CopyOnWriteArrayList<String>()
    val closes = CopyOnWriteArrayList<CloseInfo>()
    @Volatile var onAckHook: (() -> Unit)? = null

    val welcomed: Boolean get() = welcomes.isNotEmpty()
    val okAcks: Int get() = acks.count { it }

    override fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) {
        welcomes += welcome
    }

    override fun onAck(generation: Long, ok: Boolean, rttMs: Long?) {
        acks += ok
        if (rttMs != null) rtts += rttMs
        onAckHook?.invoke()
    }

    override fun onServerError(generation: Long, code: String) {
        errors += code
    }

    override fun onClosed(info: CloseInfo) {
        closes += info
    }

    fun awaitWelcome(timeoutMs: Long = 8_000): ServerMessage.Welcome {
        waitUntil({ "welcome (closes so far: $closes)" }, timeoutMs) { welcomed || closes.isNotEmpty() }
        if (!welcomed) throw AssertionError("closed instead of welcomed: ${closes.first()}")
        return welcomes.first()
    }

    fun awaitClose(timeoutMs: Long = 8_000): CloseInfo {
        waitUntil("the connection to close", timeoutMs) { closes.isNotEmpty() }
        return closes.first()
    }
}

/**
 * A PhoneCamClient on a real-time single-thread scheduler, like the app's main thread.
 * [close] shuts both down.
 */
class ClientHandle(timeouts: PhoneCamClient.Timeouts = PhoneCamClient.Timeouts()) : AutoCloseable {
    val executor: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
        Thread(r, "e2e-client-main").apply { isDaemon = true }
    }
    val client = PhoneCamClient(ExecutorScheduler(executor), timeouts = timeouts)

    fun connect(h: Harness, token: String, rec: Recorder, label: String = "A", host: Ipv4 = h.host, pin: Fingerprint = h.pin): Long =
        client.connect(host, h.port, pin, token, E2eDevice.name(label), E2eDevice.userAgent, rec)

    /** Offers [n] frames, each only once the window has room (like the encoder); waits for the acks. */
    fun streamPaced(rec: Recorder, n: Int, frames: List<ByteArray> = SyntheticFrames.small) {
        val start = rec.acks.size
        for (i in 0 until n) {
            waitUntil({ "room in the frame window for frame $i (${client.stats()})" }) { client.canSendFrameNow() }
            assertTrue("frame $i accepted", client.sendFrame(frames[i % frames.size]))
        }
        waitUntil({ "$n acks (got ${rec.acks.size - start}; closes ${rec.closes})" }) { rec.acks.size >= start + n }
    }

    override fun close() {
        client.shutdown(500)
        executor.shutdownNow()
    }
}

/** Closes everything a test opened, newest first, even when the test failed. */
class Closer : AutoCloseable {
    private val items = ArrayList<AutoCloseable>()

    fun <T : AutoCloseable> add(item: T): T = item.also { synchronized(items) { items.add(it) } }

    override fun close() {
        val all = synchronized(items) { items.reversed().also { items.clear() } }
        var first: Throwable? = null
        for (item in all) {
            try {
                item.close()
            } catch (t: Throwable) {
                if (first == null) first = t
            }
        }
        first?.let { throw it }
    }
}

/**
 * Synthetic camera pictures: real 1280x720 baseline JPEGs drawn with java.awt, different in
 * every frame (moving gradient and shapes plus sensor-like noise, so they are about the size
 * of a real 720p camera frame instead of a few kilobytes of flat colour).
 */
object SyntheticFrames {
    const val WIDTH = 1280
    const val HEIGHT = 720

    /** 150 different frames for the throughput test (made once per test JVM, in parallel). */
    val streaming: List<ByteArray> by lazy { make(150) }

    /** A few frames for the other tests (the first of [streaming]). */
    val small: List<ByteArray> get() = streaming.subList(0, 12)

    /**
     * Makes the frames now (about 1.3 s of CPU on 4 cores, the first time only). Every test
     * class calls this from @BeforeClass, so no test pays for it inside a real-time wait (the
     * camera thread of a [ServiceSim] would otherwise build them while the controller connects).
     */
    fun prepare() {
        streaming
    }

    private fun make(count: Int): List<ByteArray> {
        val out = arrayOfNulls<ByteArray>(count)
        IntStream.range(0, count).parallel().forEach { out[it] = jpeg(it) }
        return out.map { it!! }
    }

    fun jpeg(index: Int, width: Int = WIDTH, height: Int = HEIGHT, quality: Float = 0.8f): ByteArray {
        val img = BufferedImage(width, height, BufferedImage.TYPE_INT_RGB)
        val g = img.createGraphics()
        try {
            val hue = (index % 60) / 60f
            g.paint = GradientPaint(
                (index * 17 % width).toFloat(), 0f, Color.getHSBColor(hue, 0.6f, 0.9f),
                width.toFloat(), height.toFloat(), Color.getHSBColor(1f - hue, 0.7f, 0.3f),
            )
            g.fillRect(0, 0, width, height)
            val rnd = Random(index.toLong())
            repeat(24) {
                g.color = Color(rnd.nextInt(0x1000000))
                val x = (rnd.nextInt(width) + index * 9) % width
                val y = (rnd.nextInt(height) + index * 5) % height
                val w = 40 + rnd.nextInt(260)
                val h = 40 + rnd.nextInt(200)
                if (it % 2 == 0) g.fillOval(x, y, w, h) else g.fillRect(x, y, w, h)
            }
            // A frame counter as 8 black/white bars (no fonts needed in a headless JVM).
            for (bit in 0 until 8) {
                g.color = if ((index shr bit) and 1 == 1) Color.WHITE else Color.BLACK
                g.fillRect(24 + bit * 36, 24, 32, 32)
            }
        } finally {
            g.dispose()
        }
        // Sensor-like noise: what makes real camera JPEGs ~100 KB instead of ~20 KB.
        val px = (img.raster.dataBuffer as DataBufferInt).data
        val noise = Random(index * 7919L + 1)
        for (i in px.indices) {
            val n = noise.nextInt(-6, 7)
            val p = px[i]
            val r = ((p shr 16 and 0xFF) + n).coerceIn(0, 255)
            val gg = ((p shr 8 and 0xFF) + n).coerceIn(0, 255)
            val b = ((p and 0xFF) + n).coerceIn(0, 255)
            px[i] = (r shl 16) or (gg shl 8) or b
        }
        val writer = ImageIO.getImageWritersByFormatName("jpeg").next()
        val bytes = ByteArrayOutputStream(160 * 1024)
        try {
            MemoryCacheImageOutputStream(bytes).use { out ->
                writer.output = out
                val param = writer.defaultWriteParam
                param.compressionMode = ImageWriteParam.MODE_EXPLICIT
                param.compressionQuality = quality
                writer.write(null, IIOImage(img, null, null), param)
            }
        } finally {
            writer.dispose()
        }
        return bytes.toByteArray()
    }
}

/**
 * The one line the lead copies into the PR, also written to build/e2e/E2E-METRICS.txt.
 * Its rate is `wire_fps`, labelled `encode=excluded cap=none`: transport throughput of frames
 * made beforehand and sent as fast as the window allows, NOT the app's frame rate (the app
 * encodes each camera frame and sends at most the laptop's 30 fps).
 */
object Metrics {
    fun report(values: List<Pair<String, Any>>) {
        val line = "E2E-METRICS " + values.joinToString(" ") { (k, v) ->
            "$k=" + when (v) {
                is Double -> String.format(Locale.ROOT, "%.1f", v)
                else -> v.toString()
            }
        }
        println(line)
        try {
            Harness.workDir.mkdirs()
            File(Harness.workDir, "E2E-METRICS.txt").writeText(line + "\n")
        } catch (_: Exception) {
            // the printed line is what matters
        }
    }
}
