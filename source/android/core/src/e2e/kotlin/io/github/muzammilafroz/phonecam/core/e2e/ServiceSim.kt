package io.github.muzammilafroz.phonecam.core.e2e

import io.github.muzammilafroz.phonecam.core.ExecutorScheduler
import io.github.muzammilafroz.phonecam.core.ManualScheduler
import io.github.muzammilafroz.phonecam.core.control.CameraCondition
import io.github.muzammilafroz.phonecam.core.control.Effect
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.control.StreamController
import io.github.muzammilafroz.phonecam.core.net.Discovery
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.net.ScanCancellation
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.stream.PhoneCamClient
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import java.util.concurrent.Callable
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * The app's StreamService on the JVM, minus Android: core's [StreamController] wired to a real
 * [PhoneCamClient], real [Discovery] and a fake camera, exactly the way the brief's service
 * executes the controller's effects.
 *
 * Threads, like the app: one "main" thread runs the client's callbacks and every controller
 * call. Network time is REAL (the client's scheduler is that thread), but the CONTROLLER's
 * timers run on a virtual clock ([time], a ManualScheduler pumped on the main thread by
 * [advance]): the 10 s / 30 min policies are checked at their exact values without waiting
 * for them, and nothing is retried unless the test moves the clock (which is how "no automatic
 * retry" is proven).
 *
 * The camera: BindCamera opens it at once (CameraX reports OPEN); while bound, a frame thread
 * offers a synthetic JPEG every [frameIntervalMs] when the client has room, like the encoder.
 */
class ServiceSim(
    private val name: String,
    host: Ipv4,
    private val port: Int,
    private val pin: Fingerprint,
    token: String,
    /** Hosts a discovery scan probes (brief 9.2: 127.0.0.1–127.0.0.20). */
    private val candidates: List<Ipv4> = emptyList(),
    private val frameIntervalMs: Long = 50,
    cameraLabel: String = "Back camera",
) : AutoCloseable {
    private val main: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
        Thread(r, "sim-$name-main").apply { isDaemon = true }
    }

    /** The controller's virtual clock (starts at 0). */
    val time = ManualScheduler(startMs = 0)
    val client = PhoneCamClient(ExecutorScheduler(main))
    private val controller = StreamController(
        StreamController.Config(host = host, port = port, laptopName = null, cameraLabel = cameraLabel),
        scheduler = time,
        clock = time,
        isHostAllowed = { E2ePolicy.allows(it) },
        effects = { execute(it) },
    )

    @Volatile private var token: String? = token
    @Volatile var cameraBound = false
        private set
    @Volatile var forgotten = false
        private set
    @Volatile var stopReason: StopReason? = null
        private set
    @Volatile private var closed = false
    @Volatile private var scan: ScanCancellation? = null

    val effects = CopyOnWriteArrayList<Effect>()
    /** Every connection end reported by the client (also those the controller then ignores). */
    val closes = CopyOnWriteArrayList<CloseInfo>()
    val welcomes = CopyOnWriteArrayList<ServerMessage.Welcome>()
    val acks = AtomicInteger()
    val framesOffered = AtomicInteger()
    val scanResults = CopyOnWriteArrayList<Ipv4?>()

    private val frameThread = Thread({ frameLoop() }, "sim-$name-camera").apply {
        isDaemon = true
        start()
    }

    // ------------------------------------------------------------------ user actions

    fun start() = onMain { controller.start() }
    fun pause() = onMain { controller.pause() }
    fun resume() = onMain { controller.resume() }
    fun reconnect() = onMain { controller.reconnect() }
    fun switchCamera(label: String) = onMain { controller.onCameraSwitched(label) }

    /** Moves the controller's virtual clock forward, running its due timers (on main). */
    fun advance(ms: Long) = onMain { time.advanceBy(ms) }

    val status: Status get() = onMain { controller.status.status }
    val isRunning: Boolean get() = onMain { controller.isRunning }
    val connects: List<Effect.Connect> get() = effects.filterIsInstance<Effect.Connect>()

    fun awaitStatus(wanted: Status, timeoutMs: Long = 8_000) {
        // The message is built at the timeout: the status and closes as they were then.
        waitUntil({ "$name: status $wanted (now ${statusSafe()}; closes $closes)" }, timeoutMs) { status == wanted }
    }

    private fun statusSafe(): String = try {
        status.name
    } catch (e: Exception) {
        "?"
    }

    fun <T> onMain(block: () -> T): T = main.submit(Callable { block() }).get(10, TimeUnit.SECONDS)

    // ------------------------------------------------------------------ effects (on main)

    private fun execute(effect: Effect) {
        effects += effect
        when (effect) {
            is Effect.BindCamera -> {
                cameraBound = true
                // CameraX would report OPEN shortly after binding.
                main.execute { controller.onCameraCondition(CameraCondition.OPEN) }
            }
            Effect.UnbindCamera -> cameraBound = false
            is Effect.Connect -> connect(effect)
            Effect.Disconnect -> client.close()
            is Effect.StartDiscovery -> startScan(effect)
            Effect.StopDiscovery -> scan?.cancel()
            is Effect.SendState -> client.sendState(effect.live, effect.cameraLabel)
            is Effect.HostChanged -> Unit // recorded in effects
            Effect.ForgetPairing -> {
                token = null
                forgotten = true
            }
            is Effect.ShowStatus -> Unit
            is Effect.StopService -> stopReason = effect.reason
            is Effect.Log -> Unit
        }
    }

    private fun connect(effect: Effect.Connect) {
        val id = effect.connectionId
        val t = token
        if (t == null) {
            main.execute { controller.onConnectionClosed(id, CloseInfo(0, null, failure = CloseFailure.NETWORK)) }
            return
        }
        client.connect(effect.host, effect.port, pin, t, E2eDevice.name(name), E2eDevice.userAgent, object : PhoneCamClient.Listener {
            override fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) {
                welcomes += welcome
                controller.onWelcome(id, welcome)
            }

            override fun onAck(generation: Long, ok: Boolean, rttMs: Long?) {
                acks.incrementAndGet()
            }

            override fun onClosed(info: CloseInfo) {
                closes += info
                controller.onConnectionClosed(id, info)
            }
        })
    }

    private fun startScan(effect: Effect.StartDiscovery) {
        scan?.cancel()
        val cancel = ScanCancellation()
        scan = cancel
        val t = Thread({
            val found = Discovery.scan(candidates, effect.port, pin, cancel = cancel)
            scanResults += found
            if (!closed) main.execute { controller.onDiscoveryResult(effect.scanId, found) }
        }, "sim-$name-scan")
        t.isDaemon = true
        t.start()
    }

    // ------------------------------------------------------------------ camera frames

    private fun frameLoop() {
        val frames = SyntheticFrames.small
        var i = 0
        while (!closed) {
            if (cameraBound && client.canSendFrameNow()) {
                if (client.sendFrame(frames[i % frames.size])) framesOffered.incrementAndGet()
                i++
            }
            try {
                Thread.sleep(frameIntervalMs)
            } catch (_: InterruptedException) {
                return
            }
        }
    }

    override fun close() {
        closed = true
        frameThread.interrupt()
        scan?.cancel()
        client.shutdown(500)
        main.shutdownNow()
    }
}
