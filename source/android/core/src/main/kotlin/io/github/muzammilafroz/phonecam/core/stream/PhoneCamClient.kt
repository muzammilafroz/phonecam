package io.github.muzammilafroz.phonecam.core.stream

import io.github.muzammilafroz.phonecam.core.Cancellable
import io.github.muzammilafroz.phonecam.core.Clock
import io.github.muzammilafroz.phonecam.core.Scheduler
import io.github.muzammilafroz.phonecam.core.Text
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.protocol.ClientMessages
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.tls.Fingerprint
import io.github.muzammilafroz.phonecam.core.tls.PinnedTls
import io.github.muzammilafroz.phonecam.core.tls.isPinMismatch
import okhttp3.HttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import java.time.Duration
import javax.net.SocketFactory

/**
 * The phone's side of the laptop's WebSocket protocol, version 1 (brief 4.3): one connection
 * at a time to `wss://<host>:<port>/ws`, TLS pinned to the laptop's certificate.
 *
 * Lifecycle: [connect] opens a connection and returns its GENERATION number; it closes any
 * previous connection first. On open the client sends `hello` at once and expects `welcome`
 * within 10 s. After `welcome` it pings every 5 s and treats 15 s without ANY message from the
 * laptop as a dead connection. Every connection ends with exactly one
 * [Listener.onClosed] — unless [close] or a newer [connect] ended it first: events of a
 * connection that is no longer current are dropped (a 4409 aimed at an old duplicate
 * connection must never stop the app).
 *
 * Frames: [sendFrame] with flow control ([FlowControl]): never more than `max_in_flight`
 * frames unacknowledged; while the window is full the newest frame waits and is sent the
 * moment an ack frees a slot. Ack times feed [AdaptiveQuality]; read [jpegQuality] before
 * encoding each frame.
 *
 * Threading: every public method is thread-safe (an internal lock serialises state; OkHttp
 * calls back on its own threads). [Listener] methods always run on the [scheduler]'s thread,
 * never on an OkHttp thread and never while the lock is held, so a listener may call back into
 * the client. Timers (connect/welcome timeouts, pings, the silence watchdog) also run on the
 * scheduler.
 *
 * @param baseClient optional OkHttpClient to derive connections from (shares its dispatcher
 *   and connection pool; its timeouts are kept). Null: the client makes its own. Either way,
 *   call [shutdown] before the service stops: it cancels any socket still closing (and
 *   releases the client's own threads).
 */
class PhoneCamClient @JvmOverloads constructor(
    private val scheduler: Scheduler,
    private val clock: Clock = Clock.MONOTONIC,
    baseClient: OkHttpClient? = null,
    qualityPreset: QualityPreset = QualityPreset.DEFAULT,
    private val timeouts: Timeouts = Timeouts(),
) {
    /** Timing of the protocol. Tests may shorten them; the app uses the defaults. */
    data class Timeouts(
        /** The WebSocket must open (TCP + TLS + HTTP upgrade) within this time. */
        val connectMs: Long = 8_000L,
        /** `welcome` must arrive this long after the socket opened (and `hello` was sent). */
        val welcomeMs: Long = 10_000L,
        /** A ping every this often after `welcome`. */
        val pingIntervalMs: Long = 5_000L,
        /** Nothing from the laptop for this long after `welcome` = dead connection. */
        val silenceMs: Long = 15_000L,
        /** How often the silence watchdog looks. */
        val watchdogIntervalMs: Long = 1_000L,
    )

    /** Callbacks for one connection. All run on the scheduler's thread; all optional. */
    interface Listener {
        /** The laptop accepted the token. Frames may be sent from now on. */
        fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) {}

        /** One frame was acknowledged ([ok] false = the laptop couldn't decode it). */
        fun onAck(generation: Long, ok: Boolean, rttMs: Long?) {}

        /** `{"type":"error","code":…}` arrived (the close usually follows). */
        fun onServerError(generation: Long, code: String) {}

        /** The connection ended (once per connection; never after [close]). */
        fun onClosed(info: CloseInfo) {}
    }

    /** A snapshot for the UI and diagnostics. */
    data class Stats(
        val generation: Long,
        val welcomed: Boolean,
        val inFlight: Int,
        val maxInFlight: Int,
        val framesSent: Long,
        val framesAcked: Long,
        val framesRejected: Long,
        val framesDroppedWhileWaiting: Long,
        /** Frames per second the laptop accepted over the last ~2 s. */
        val ackedFps: Double,
        /** Average time from sending a frame to its ack over the last ~2 s, or null. */
        val averageAckMs: Double?,
        /** Round trip of the last ping, or null. */
        val lastPingRttMs: Long?,
        val jpegQuality: Int,
    )

    private val ownsBase = baseClient == null
    private val base: OkHttpClient = baseClient ?: OkHttpClient.Builder()
        .connectTimeout(Duration.ofMillis(PinnedTls.DEFAULT_CONNECT_TIMEOUT_MS))
        .readTimeout(Duration.ofMillis(PinnedTls.DEFAULT_READ_TIMEOUT_MS))
        .writeTimeout(Duration.ofMillis(PinnedTls.DEFAULT_WRITE_TIMEOUT_MS))
        .build()

    private val lock = Any()
    private var nextGeneration = 0L
    private var current: Conn? = null
    /** Connections whose socket hasn't ended yet (including closed ones still closing). */
    private val liveSockets = LinkedHashSet<Conn>()
    private val flow = FlowControl<ByteString>(VideoFormat.DEFAULT.maxInFlight)
    private val quality = AdaptiveQuality(qualityPreset, clock)
    private val ackTimes = ArrayDeque<Long>()
    private val rttSamples = ArrayDeque<LongArray>() // [time, rtt]
    private var framesSent = 0L
    private var framesAcked = 0L
    private var framesRejected = 0L
    private var liveSince = 0L
    private var lastPingRttMs: Long? = null

    /** One connection attempt. Mutable fields are guarded by [lock]. */
    private inner class Conn(val generation: Long, val listener: Listener, var token: String?, val clientName: String, val userAgent: String) {
        var ws: WebSocket? = null
        /** The OkHttp WebSocket, even if this connection was already ended (for [shutdown]). */
        var socket: WebSocket? = null
        /** OkHttp reported this socket's end (onClosed/onFailure). */
        var socketEnded = false
        var opened = false
        var welcomed = false
        var welcome: ServerMessage.Welcome? = null
        var done = false
        var lastMessageAt = 0L
        var sawRevoked = false
        var sawReplaced = false
        var sawBye = false
        var sawErrorCode: String? = null
        val timers = ArrayList<Cancellable>(4)

        fun cancelTimers() {
            timers.forEach { it.cancel() }
            timers.clear()
        }
    }

    /** The generation of the current (or last) connection; 0 before the first [connect]. */
    val generation: Long get() = synchronized(lock) { current?.generation ?: nextGeneration }

    /** True while the current connection has been welcomed and is open. */
    val isWelcomed: Boolean get() = synchronized(lock) { current?.let { it.welcomed && !it.done } == true }

    /** The current connection's welcome, or null. */
    val welcome: ServerMessage.Welcome? get() = synchronized(lock) { current?.takeIf { !it.done }?.welcome }

    /** The JPEG quality (0..100) to encode the next frame with. */
    val jpegQuality: Int get() = synchronized(lock) { quality.jpegQuality }

    /** The user's quality preset. Lowering it takes effect at once. */
    var qualityPreset: QualityPreset
        get() = synchronized(lock) { quality.preset }
        set(value) = synchronized(lock) { quality.preset = value }

    /**
     * Opens a new connection (closing the current one, whose events are then dropped) and
     * returns its generation. [token] is the device secret: it is sent only in `hello` and
     * never logged. [host] must already have passed the address policy.
     *
     * @param socketFactory sockets for a specific network (Android: the Wi-Fi `Network`'s
     *   factory), or null for the default.
     */
    @JvmOverloads
    fun connect(
        host: Ipv4,
        port: Int,
        pin: Fingerprint,
        token: String,
        clientName: String,
        userAgent: String,
        listener: Listener,
        socketFactory: SocketFactory? = null,
    ): Long {
        require(port in 1..65535) { "port must be 1..65535" }
        require(token.isNotEmpty()) { "token must not be empty" }
        val conn: Conn
        synchronized(lock) {
            endCurrentLocked()
            conn = Conn(++nextGeneration, listener, token, clientName, userAgent)
            current = conn
            resetTransportLocked(VideoFormat.DEFAULT.maxInFlight)
        }
        val ws = try {
            val url = HttpUrl.Builder().scheme("https").host(host.toString()).port(port).addPathSegment("ws").build()
            val request = Request.Builder()
                .url(url)
                .header("Origin", originFor(host, port))
                // HTTP header values must be printable ASCII (OkHttp throws otherwise).
                .header("User-Agent", Text.asciiPrintable(userAgent))
                .build()
            PinnedTls.client(pin, socketFactory, base).newWebSocket(request, SocketListener(conn))
        } catch (e: RuntimeException) {
            // Never leave the caller waiting: report it like any failed connection.
            synchronized(lock) { if (current === conn) finishLocked(conn, null, null, CloseFailure.NETWORK) }
            return conn.generation
        }
        synchronized(lock) {
            conn.socket = ws
            if (!conn.socketEnded) liveSockets += conn
            if (conn.done) {
                ws.cancel()
            } else {
                conn.ws = ws
                conn.timers += scheduler.schedule(timeouts.connectMs) { onConnectTimeout(conn) }
            }
        }
        return conn.generation
    }

    /**
     * Closes the current connection normally (1000). No [Listener.onClosed] follows: events of
     * this connection are dropped from now on. The laptop has at most
     * [PinnedTls.WEBSOCKET_CLOSE_TIMEOUT_MS] to answer the close frame, then the socket is
     * cancelled; [shutdown] cancels it at once after a short grace.
     */
    fun close() {
        synchronized(lock) { endCurrentLocked() }
    }

    /**
     * [close]s, then makes sure no socket is left once it returns (Android 15+ refuses network
     * use after the service stopped): it waits at most [closeGraceMs] for the laptop to answer
     * the close frame(s) (usually a few milliseconds), then cancels whatever is still open,
     * including sockets of connections closed earlier. Finally releases the client's own
     * threads and connections. Blocks for at most [closeGraceMs]; no listener call follows.
     */
    @JvmOverloads
    fun shutdown(closeGraceMs: Long = SHUTDOWN_GRACE_MS) {
        close()
        val deadline = System.nanoTime() + closeGraceMs.coerceAtLeast(0L) * 1_000_000L
        try {
            while (synchronized(lock) { liveSockets.isNotEmpty() } && System.nanoTime() < deadline) Thread.sleep(5)
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt() // cancel at once below
        }
        val left = synchronized(lock) { liveSockets.mapNotNull { it.socket }.also { liveSockets.clear() } }
        left.forEach { it.cancel() }
        if (ownsBase) {
            base.dispatcher.executorService.shutdown()
            base.connectionPool.evictAll()
        }
    }

    /** Sockets not yet ended (closing ones included). For tests. */
    internal fun liveSocketCount(): Int = synchronized(lock) { liveSockets.size }

    /**
     * True if a frame offered now would be sent at once (welcomed and the window has room).
     * The encoder may skip work while this is false and a frame is already waiting.
     */
    fun canSendFrameNow(): Boolean = synchronized(lock) {
        val c = current
        c != null && c.welcomed && !c.done && flow.hasRoom
    }

    /**
     * Offers one JPEG (the first [length] bytes of [jpeg]; copied, so the caller may reuse the
     * buffer). Returns true if it was sent, or kept as the newest frame to send when an ack
     * frees a slot; false if refused: not welcomed, closed, empty, or over 4 MiB (the quality
     * then drops to the minimum).
     */
    @JvmOverloads
    fun sendFrame(jpeg: ByteArray, length: Int = jpeg.size): Boolean {
        require(length in 0..jpeg.size) { "length out of range" }
        if (length == 0) return false
        if (length > MAX_FRAME_BYTES) {
            synchronized(lock) { quality.onFrameTooBig() }
            return false
        }
        val frame = jpeg.toByteString(0, length)
        synchronized(lock) {
            val c = current ?: return false
            if (!c.welcomed || c.done) return false
            val toSend = flow.offer(frame, clock.nowMs()) ?: return true
            return sendFrameLocked(c, toSend)
        }
    }

    /**
     * Sends `{"type":"state","state":"live"|"paused","camera":…}`. False if not welcomed.
     */
    fun sendState(live: Boolean, cameraLabel: String): Boolean = synchronized(lock) {
        val c = current
        if (c == null || !c.welcomed || c.done) return false
        c.ws?.send(ClientMessages.state(live, cameraLabel)) == true
    }

    /** A snapshot of the counters (thread-safe). */
    fun stats(): Stats = synchronized(lock) {
        val now = clock.nowMs()
        pruneLocked(now)
        val n = ackTimes.count { it >= now - STATS_WINDOW_MS }
        val span = (now - liveSince).coerceIn(500L, STATS_WINDOW_MS)
        val recent = rttSamples.filter { it[0] >= now - STATS_WINDOW_MS }
        val c = current
        Stats(
            generation = c?.generation ?: nextGeneration,
            welcomed = c != null && c.welcomed && !c.done,
            inFlight = flow.inFlight,
            maxInFlight = flow.maxInFlight,
            framesSent = framesSent,
            framesAcked = framesAcked,
            framesRejected = framesRejected,
            framesDroppedWhileWaiting = flow.droppedPending,
            ackedFps = n * 1000.0 / span,
            averageAckMs = if (recent.isEmpty()) null else recent.sumOf { it[1] }.toDouble() / recent.size,
            lastPingRttMs = lastPingRttMs,
            jpegQuality = quality.jpegQuality,
        )
    }

    // ------------------------------------------------------------------ internals (locked)

    private fun endCurrentLocked() {
        val c = current ?: return
        current = null // from now on nothing of this connection reaches its listener
        if (!c.done) {
            c.done = true
            c.cancelTimers()
            val ws = c.ws
            if (ws != null) {
                if (c.opened) ws.close(CLOSE_NORMAL, null) else ws.cancel()
            }
        }
        c.token = null
        resetTransportLocked(flow.maxInFlight)
    }

    private fun resetTransportLocked(maxInFlight: Int) {
        flow.reset(maxInFlight)
        ackTimes.clear()
        rttSamples.clear()
        val now = clock.nowMs()
        liveSince = now
        quality.resetWindow(now)
        lastPingRttMs = null
    }

    private fun sendFrameLocked(c: Conn, frame: ByteString): Boolean {
        val ws = c.ws
        if (ws == null) {
            flow.unsend()
            return false
        }
        // OkHttp closes a WebSocket whose outgoing queue passes 16 MiB: keep well below that.
        val queued = ws.queueSize()
        if (queued > 0 && queued + frame.size > MAX_QUEUE_BYTES) {
            flow.unsend()
            return false
        }
        if (!ws.send(frame)) {
            flow.unsend()
            return false
        }
        framesSent++
        return true
    }

    private fun pruneLocked(now: Long) {
        val cutoff = now - STATS_WINDOW_MS
        while (ackTimes.isNotEmpty() && ackTimes.first() < cutoff) ackTimes.removeFirst()
        while (rttSamples.isNotEmpty() && rttSamples.first()[0] < cutoff) rttSamples.removeFirst()
    }

    /** Posts [block] to the listener of [c] if [c] is still the current connection by then. */
    private fun post(c: Conn, block: (Listener) -> Unit) {
        scheduler.execute {
            val stillCurrent = synchronized(lock) { current === c }
            if (stillCurrent) block(c.listener)
        }
    }

    /** Ends [c] (under the lock) and reports it once. */
    private fun finishLocked(c: Conn, code: Int?, reason: String?, failure: CloseFailure?, httpStatus: Int? = null) {
        if (c.done) return
        c.done = true
        c.cancelTimers()
        c.token = null
        val info = CloseInfo(
            generation = c.generation,
            code = code,
            reason = reason?.take(MAX_REASON_CHARS),
            sawRevoked = c.sawRevoked,
            sawReplaced = c.sawReplaced,
            sawBye = c.sawBye,
            sawErrorCode = c.sawErrorCode,
            failure = failure,
            httpStatus = httpStatus,
            wasWelcomed = c.welcomed,
        )
        if (current === c) resetTransportLocked(flow.maxInFlight)
        post(c) { it.onClosed(info) }
    }

    private fun onConnectTimeout(c: Conn): Unit = synchronized(lock) {
        if (current !== c || c.done || c.opened) return@synchronized
        c.ws?.cancel()
        finishLocked(c, null, null, CloseFailure.CONNECT_TIMEOUT)
    }

    private fun onWelcomeTimeout(c: Conn): Unit = synchronized(lock) {
        if (current !== c || c.done || c.welcomed) return@synchronized
        c.ws?.cancel()
        finishLocked(c, null, null, CloseFailure.WELCOME_TIMEOUT)
    }

    private fun sendPing(c: Conn): Unit = synchronized(lock) {
        if (current !== c || c.done || !c.welcomed) return@synchronized
        c.ws?.send(ClientMessages.ping(clock.nowMs()))
        c.timers += scheduler.schedule(timeouts.pingIntervalMs) { sendPing(c) }
    }

    private fun checkSilence(c: Conn): Unit = synchronized(lock) {
        if (current !== c || c.done || !c.welcomed) return@synchronized
        if (clock.nowMs() - c.lastMessageAt > timeouts.silenceMs) {
            c.ws?.cancel()
            finishLocked(c, null, null, CloseFailure.SILENCE)
        } else {
            c.timers += scheduler.schedule(timeouts.watchdogIntervalMs) { checkSilence(c) }
        }
    }

    private fun onText(c: Conn, text: String) {
        synchronized(lock) {
            if (current !== c || c.done) return
            val now = clock.nowMs()
            c.lastMessageAt = now
            when (val msg = ServerMessage.parse(text)) {
                is ServerMessage.Welcome -> {
                    if (c.welcomed) return // a repeated welcome changes nothing
                    c.welcomed = true
                    c.welcome = msg
                    c.cancelTimers()
                    resetTransportLocked(msg.format.maxInFlight)
                    c.ws?.send(ClientMessages.ping(now))
                    c.timers += scheduler.schedule(timeouts.pingIntervalMs) { sendPing(c) }
                    c.timers += scheduler.schedule(timeouts.watchdogIntervalMs) { checkSilence(c) }
                    post(c) { it.onWelcome(c.generation, msg) }
                }
                is ServerMessage.Ack -> {
                    if (!c.welcomed) return
                    val result = flow.onAck(now)
                    val rtt = result.rttMs
                    if (rtt != null) {
                        quality.onAck(rtt, now)
                        rttSamples.addLast(longArrayOf(now, rtt))
                    }
                    if (msg.ok) {
                        framesAcked++
                        ackTimes.addLast(now)
                    } else {
                        framesRejected++
                    }
                    pruneLocked(now)
                    result.sendNow?.let { sendFrameLocked(c, it) }
                    post(c) { it.onAck(c.generation, msg.ok, rtt) }
                }
                is ServerMessage.Pong -> {
                    val t = msg.t
                    if (t != null && !t.isNaN()) {
                        val rtt = now - t.toLong()
                        if (rtt in 0..60_000) lastPingRttMs = rtt
                    }
                }
                is ServerMessage.Error -> {
                    c.sawErrorCode = msg.code
                    post(c) { it.onServerError(c.generation, msg.code) }
                }
                ServerMessage.Revoked -> c.sawRevoked = true
                ServerMessage.Replaced -> c.sawReplaced = true
                ServerMessage.Bye -> c.sawBye = true
                ServerMessage.Unknown -> Unit // forward compatibility: ignore
            }
        }
    }

    private inner class SocketListener(private val c: Conn) : WebSocketListener() {
        private fun socketEndedLocked() {
            c.socketEnded = true
            liveSockets.remove(c)
        }

        override fun onOpen(webSocket: WebSocket, response: Response) {
            synchronized(lock) {
                if (current !== c || c.done) {
                    webSocket.cancel()
                    return
                }
                c.ws = webSocket
                c.opened = true
                c.lastMessageAt = clock.nowMs()
                c.cancelTimers()
                val token = c.token
                c.token = null // only needed for this one message
                if (token == null || !webSocket.send(ClientMessages.hello(token, c.clientName, c.userAgent))) {
                    webSocket.cancel()
                    finishLocked(c, null, null, CloseFailure.NETWORK)
                    return
                }
                c.timers += scheduler.schedule(timeouts.welcomeMs) { onWelcomeTimeout(c) }
            }
        }

        override fun onMessage(webSocket: WebSocket, text: String) = onText(c, text)

        override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
            // The laptop never sends binary messages; count it as a sign of life only.
            synchronized(lock) { if (current === c && !c.done) c.lastMessageAt = clock.nowMs() }
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            // Answer the laptop's close frame so the connection ends cleanly.
            webSocket.close(CLOSE_NORMAL, null)
            synchronized(lock) {
                if (current === c) finishLocked(c, code, reason, null)
            }
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            synchronized(lock) {
                socketEndedLocked()
                if (current === c) finishLocked(c, code, reason, null)
            }
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            synchronized(lock) {
                socketEndedLocked()
                if (current !== c) return
                when {
                    isPinMismatch(t) -> finishLocked(c, null, null, CloseFailure.CERTIFICATE_MISMATCH)
                    response != null && response.code != 101 ->
                        finishLocked(c, null, null, CloseFailure.HTTP_REFUSED, httpStatus = response.code)
                    else -> finishLocked(c, null, null, CloseFailure.NETWORK)
                }
            }
        }
    }

    companion object {
        /** The laptop refuses bigger frames. */
        const val MAX_FRAME_BYTES = 4 * 1024 * 1024

        /** Don't queue more than this in OkHttp's outgoing buffer (its hard limit is 16 MiB). */
        const val MAX_QUEUE_BYTES = 8L * 1024 * 1024

        const val CLOSE_NORMAL = 1000
        const val STATS_WINDOW_MS = 2_000L

        /** How long [shutdown] waits for the laptop to answer a close frame. */
        const val SHUTDOWN_GRACE_MS = 500L
        private const val MAX_REASON_CHARS = 123

        /**
         * The `Origin` the laptop expects: `https://` + the Host header OkHttp sends, which
         * leaves out the port when it is 443.
         */
        @JvmStatic
        fun originFor(host: Ipv4, port: Int): String = if (port == 443) "https://$host" else "https://$host:$port"
    }
}
