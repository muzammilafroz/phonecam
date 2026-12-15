package io.github.muzammilafroz.phonecam.core.control

import io.github.muzammilafroz.phonecam.core.Cancellable
import io.github.muzammilafroz.phonecam.core.Clock
import io.github.muzammilafroz.phonecam.core.Scheduler
import io.github.muzammilafroz.phonecam.core.net.Ipv4
import io.github.muzammilafroz.phonecam.core.protocol.CloseAction
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.protocol.VideoFormat
import io.github.muzammilafroz.phonecam.core.stream.Backoff

/**
 * What the camera is doing, mapped by the app from CameraX's `CameraState` (and the
 * [io.github.muzammilafroz.phonecam.core.stream.BlackFrameDetector]):
 *
 * | CameraX | condition |
 * |---|---|
 * | type `OPEN` | [OPEN] |
 * | type `PENDING_OPEN` (with or without error), `ERROR_CAMERA_IN_USE`, `ERROR_MAX_CAMERAS_IN_USE` | [IN_USE_BY_OTHER_APP] |
 * | `ERROR_OTHER_RECOVERABLE_ERROR` | [RECOVERABLE_ERROR] |
 * | `ERROR_CAMERA_DISABLED` | [DISABLED] |
 * | `ERROR_DO_NOT_DISTURB_MODE_ENABLED` | [DO_NOT_DISTURB] |
 * | `ERROR_CAMERA_FATAL_ERROR`, `ERROR_STREAM_CONFIG`, `ERROR_CAMERA_REMOVED` | [FATAL] |
 * | type `CLOSED` without error | [CLOSED] |
 * | `BlackFrameDetector` reported `BLACK` (Quick Settings toggle) | [QS_TOGGLE_BLACK] |
 * | `BlackFrameDetector` reported `NORMAL` | [FRAMES_NORMAL] |
 *
 * `OPENING`/`CLOSING` without an error carry no news: don't report them.
 *
 * The black-frame state is kept apart from CameraX's state: a later CameraX `OPEN` (for example
 * after another app released the camera) does NOT clear it, only [FRAMES_NORMAL] or a new bind
 * does. So call `BlackFrameDetector.reset()` whenever you execute [Effect.BindCamera] (the
 * controller forgets the black state on every bind too; the detector reports `BLACK` again
 * after ~2 s if the toggle is still off).
 */
enum class CameraCondition {
    OPEN,
    IN_USE_BY_OTHER_APP,
    RECOVERABLE_ERROR,
    DISABLED,
    DO_NOT_DISTURB,
    FATAL,
    QS_TOGGLE_BLACK,
    FRAMES_NORMAL,
    CLOSED,
}

/** The one-line state for the activity and the notification (brief 5.2, 5.6). */
enum class Status {
    /** Connecting to the laptop (or reconnecting, unreachable for less than 30 s). */
    CONNECTING,

    /** Connected; the camera is starting. */
    CAMERA_STARTING,

    /** Connected, camera open, frames flowing: "Sending camera to <laptop> · 28 fps". */
    STREAMING,

    /** The user paused: camera released, connection open, `state: paused` sent. */
    USER_PAUSED,

    /** Another app has the camera: "Paused: camera in use by another app". CameraX reopens it. */
    CAMERA_IN_USE,

    /** A recoverable camera error: "Camera paused, retrying…". */
    CAMERA_RETRYING,

    /** Camera disabled (policy, or opened without access): "Camera blocked: open PhoneCam and tap Start". */
    CAMERA_BLOCKED,

    /** Black frames with the Quick Settings toggle: "Camera access is turned off in Quick Settings…". */
    CAMERA_TOGGLE_OFF,

    /** Do Not Disturb blocks the camera (some API 28 devices): "Turn off Do Not Disturb, then tap Start". */
    DND_BLOCKED,

    /** Unreachable for 30 s or more: camera released, still trying: "Waiting for the laptop…". */
    WAITING_FOR_LAPTOP,

    /**
     * Like [WAITING_FOR_LAPTOP], and a scan found nothing: "Can't find PhoneCam on the laptop.
     * If you changed PhoneCam's port or reinstalled it there, pair again."
     */
    LAPTOP_NOT_FOUND,

    /** The laptop app quit (`bye`/1001): retrying every 10 s. */
    LAPTOP_QUIT,

    /** 4423: another phone is sending video. Camera released, no automatic retry (Reconnect). */
    BUSY,

    /** Final: 4409, another PhoneCam session took over (Reconnect = Start again). */
    REPLACED,

    /** Final: 4401/4403, the pairing is gone: "PhoneCam: pair again". */
    PAIR_AGAIN,

    /** Final: "The laptop's security certificate changed. Pair again." */
    CERT_CHANGED,

    /** Final: a fatal camera error stopped the stream. */
    CAMERA_FAILED,

    /** Final: stopped (by the user, or after 30 minutes of "laptop not found" / "busy"). */
    STOPPED,
}

/** Why the controller asked the service to stop. */
enum class StopReason {
    /** The user tapped Stop: remove the notification. */
    USER,

    /** 30 minutes without reaching the laptop: post "PhoneCam stopped: laptop not found". */
    LAPTOP_NOT_FOUND,

    /** 30 minutes in the "another phone is sending" state. */
    BUSY_TIMEOUT,

    /** 4409: post "Another PhoneCam session took over" (tap opens the app, with Reconnect). */
    REPLACED,

    /** 4401/4403/revoked/unauthorized (pairing already forgotten): post "PhoneCam: pair again". */
    PAIR_AGAIN,

    /** The pinned certificate is gone: "The laptop's security certificate changed. Pair again." */
    CERTIFICATE_CHANGED,

    /** A fatal camera error. */
    CAMERA_FAILED,
}

/**
 * Everything the UI needs to render the status line and notification. Live numbers (fps,
 * quality, ack time) come from `PhoneCamClient.stats()` and the frame-rate governor.
 *
 * @property userPaused the user's pause choice (true also while e.g. reconnecting): drives the
 *   Pause/Resume action.
 * @property stopReason set once the controller has stopped.
 * @property lastCloseCode the last WebSocket close code from the laptop (for diagnostics).
 */
data class StatusModel(
    val status: Status,
    val laptopName: String?,
    val userPaused: Boolean,
    val stopReason: StopReason? = null,
    val lastCloseCode: Int? = null,
)

/** Commands the controller gives the service. Execute them in the order they arrive. */
sealed interface Effect {
    /** Bind the CameraX use cases for [format] (rebind if already bound with another format). */
    data class BindCamera(val format: VideoFormat) : Effect

    /** Unbind the use cases only. Never stop the foreground service or change its type here. */
    data object UnbindCamera : Effect

    /**
     * Open a connection to [host]:[port] (`PhoneCamClient.connect`). Tag every event of that
     * connection with [connectionId] when passing it back (`onWelcome`, `onConnectionClosed`).
     */
    data class Connect(val connectionId: Long, val host: Ipv4, val port: Int) : Effect

    /** Close the connection (`PhoneCamClient.close`). */
    data object Disconnect : Effect

    /**
     * Scan for the laptop (`Discovery.candidatesFor` + `Discovery.scanGroups` on a background
     * thread, each group through its interface's socket factory) and report with
     * `onDiscoveryResult(scanId, match?.host, match?.iface?.name)`.
     */
    data class StartDiscovery(val scanId: Long, val lastHost: Ipv4, val port: Int) : Effect

    /** Cancel a running scan. */
    data object StopDiscovery : Effect

    /** `PhoneCamClient.sendState(live, cameraLabel)`. */
    data class SendState(val live: Boolean, val cameraLabel: String) : Effect

    /**
     * Discovery found the laptop at a new address: save it as the last host, and
     * [interfaceName] (when known) as the interface it was found on.
     */
    data class HostChanged(val host: Ipv4, val interfaceName: String? = null) : Effect

    /** Delete the token and pairing (the laptop no longer knows this phone). */
    data object ForgetPairing : Effect

    /** Show this status in the activity and (rate-limited) the notification. */
    data class ShowStatus(val model: StatusModel) : Effect

    /**
     * Stop the service. Every other effect needed before stopping (unbind, disconnect, stop
     * discovery, forget pairing) has already been emitted, so no network work is left.
     */
    data class StopService(val reason: StopReason) : Effect

    /** A line for the app log. Never contains secrets or addresses. */
    data class Log(val message: String) : Effect
}

/**
 * The foreground service's brain as a pure state machine (brief 4.3 close codes, 5.2 service
 * states, 5.4 discovery). The service turns CameraX, PhoneCamClient and discovery callbacks
 * into calls on this class and executes the [Effect]s it emits.
 *
 * Threading: NOT thread-safe. Call every method on the [scheduler]'s thread; the controller's
 * own timers run there too. Effects are delivered synchronously to [effects]; if the sink calls
 * back into the controller, that call is queued and handled after the current one, so a sink
 * may execute effects directly.
 *
 * @param isHostAllowed asks the address policy whether a host may be contacted on the phone's
 *   CURRENT networks (`policy.check(host, interfaces) is Allowed`). A refused saved host counts
 *   as unreachable (discovery then looks elsewhere).
 */
class StreamController(
    private val config: Config,
    private val scheduler: Scheduler,
    private val clock: Clock,
    private val isHostAllowed: (Ipv4) -> Boolean,
    private val effects: (Effect) -> Unit,
) {
    /** The paired laptop and the timing rules (tests may shorten the timers). */
    data class Config(
        val host: Ipv4,
        val port: Int,
        val laptopName: String? = null,
        /** The format to open the camera with before the laptop's welcome (last known, or default). */
        val format: VideoFormat = VideoFormat.DEFAULT,
        val cameraLabel: String = "",
        /** Unreachable this long: release the camera (the service keeps running). */
        val releaseCameraAfterMs: Long = 30_000L,
        /** Unreachable this long: stop the service ("laptop not found"). */
        val stopAfterUnreachableMs: Long = 30L * 60_000L,
        /** In the "busy" state this long: stop the service. */
        val stopAfterBusyMs: Long = 30L * 60_000L,
        /** Network-change rescans happen at most this often. */
        val minRescanGapMs: Long = 10_000L,
    ) {
        init {
            require(port in 1..65535) { "port must be 1..65535" }
        }
    }

    private enum class Phase { IDLE, RUNNING, STOPPED }

    private var phase = Phase.IDLE
    private var host = config.host
    private val port = config.port
    private var laptopName = config.laptopName
    private var format = config.format
    private var boundFormat: VideoFormat? = null
    private var cameraLabel = config.cameraLabel

    private var userPaused = false
    private var cameraBound = false
    private var camera = CameraCondition.CLOSED // CameraX's state only (never QS_TOGGLE_BLACK/FRAMES_NORMAL)
    private var blackFrames = false // the black-frame detector says "black"; see CameraCondition
    private var cameraBlock: CameraCondition? = null // DISABLED or DO_NOT_DISTURB: needs the user
    private var busy = false

    private var nextId = 0L
    private var connectionId = 0L
    private var connecting = false
    private var welcomed = false
    private var unreachableSince: Long? = null
    private var cameraGraceAllowed = true
    private var laptopQuit = false
    private var certMismatchPending = false

    private val reconnectBackoff = Backoff.reconnect()
    private val discoveryBackoff = Backoff.discovery()
    private var scanId = 0L
    private var scanning = false
    private var scanFoundNothing = false
    private var lastScanStartedAt: Long? = null

    private var retryTimer: Cancellable? = null
    private var releaseTimer: Cancellable? = null
    private var unreachableStopTimer: Cancellable? = null
    private var busyStopTimer: Cancellable? = null
    private var scanTimer: Cancellable? = null

    private var sentState: Pair<Boolean, String>? = null // what the laptop was told on this connection
    private var lastStatus: StatusModel? = null
    private var lastCloseCode: Int? = null
    private var terminalStatus = Status.STOPPED
    private var stopReason: StopReason? = null

    private val queue = ArrayDeque<() -> Unit>()
    private var dispatching = false

    /** The current status (also emitted as [Effect.ShowStatus] whenever it changes). */
    val status: StatusModel get() = lastStatus ?: buildStatus()

    /** True between [start] and the final [Effect.StopService]. */
    val isRunning: Boolean get() = phase == Phase.RUNNING

    // ------------------------------------------------------------------ inputs

    /**
     * The user tapped Start (the service was just started for it, or is already running):
     * bind the camera, connect. While running it also clears a pause, a camera block or the
     * busy state and reconnects at once if needed.
     */
    fun start() = dispatch {
        when (phase) {
            Phase.STOPPED -> return@dispatch
            Phase.IDLE -> {
                phase = Phase.RUNNING
                beginUnreachable(graceAllowed = true, fresh = true)
                connectNow()
            }
            Phase.RUNNING -> {
                userPaused = false
                cameraBlock = null
                if (busy) leaveBusy()
                if (!welcomed) {
                    beginUnreachable(graceAllowed = true, fresh = true)
                    reconnectBackoff.reset()
                    if (!certMismatchPending) connectNow()
                }
            }
        }
        reconcile()
    }

    /** Pause: release the camera, keep the connection, tell the laptop `paused`. */
    fun pause() = dispatch {
        if (phase != Phase.RUNNING) return@dispatch
        userPaused = true
        reconcile()
    }

    /** Resume after a pause (also clears a camera block: the user acted). */
    fun resume() = dispatch {
        if (phase != Phase.RUNNING) return@dispatch
        userPaused = false
        cameraBlock = null
        reconcile()
    }

    /** The user tapped Stop: release everything and stop the service. */
    fun stop() = dispatch {
        if (phase == Phase.STOPPED) return@dispatch
        if (phase == Phase.IDLE) phase = Phase.RUNNING
        finish(Status.STOPPED, StopReason.USER)
    }

    /**
     * The user tapped Reconnect (busy, waiting for the laptop, …): try the saved host now. After
     * "busy" the camera is bound again only once the laptop welcomes us. The user acted, so the
     * 30-minute "laptop not found" clock starts again from now (the camera's 30 s release
     * timer is left as it is: a released camera stays released until the laptop answers).
     */
    fun reconnect() = dispatch {
        if (phase != Phase.RUNNING || welcomed) return@dispatch
        if (busy) {
            leaveBusy()
            beginUnreachable(graceAllowed = false, fresh = true)
        } else if (unreachableSince == null) {
            beginUnreachable(graceAllowed = false, fresh = true)
        } else {
            restartUnreachableStopTimer()
        }
        reconnectBackoff.reset()
        // While a certificate mismatch is being checked (one scan), the old address is not retried.
        if (!certMismatchPending) connectNow()
        reconcile()
    }

    /** A new camera condition (see [CameraCondition] for the mapping). Ignored while unbound. */
    fun onCameraCondition(condition: CameraCondition) = dispatch {
        if (phase != Phase.RUNNING || !cameraBound) return@dispatch
        when (condition) {
            CameraCondition.FATAL -> {
                finish(Status.CAMERA_FAILED, StopReason.CAMERA_FAILED)
                return@dispatch
            }
            CameraCondition.DISABLED, CameraCondition.DO_NOT_DISTURB -> {
                cameraBlock = condition
                emit(Effect.Log("Camera blocked (${condition.name.lowercase()}); waiting for the user to tap Start."))
            }
            CameraCondition.QS_TOGGLE_BLACK -> blackFrames = true
            CameraCondition.FRAMES_NORMAL -> blackFrames = false
            else -> camera = condition
        }
        reconcile()
    }

    /**
     * The camera changed (Switch camera). The service rebinds the camera itself (with the
     * other selector) if it is bound, and keeps reporting that camera's conditions; the
     * controller tells the laptop the new [label] (the state is resent at once if connected).
     */
    fun onCameraSwitched(label: String) = dispatch {
        cameraLabel = label
        reconcile()
    }

    /** The laptop welcomed connection [connectionId]. Stale connections are ignored. */
    fun onWelcome(connectionId: Long, welcome: ServerMessage.Welcome) = dispatch {
        if (phase != Phase.RUNNING || connectionId != this.connectionId || welcomed || busy) return@dispatch
        welcomed = true
        connecting = false
        if (welcome.laptop.isNotEmpty()) laptopName = welcome.laptop
        format = welcome.format
        reconnectBackoff.reset()
        discoveryBackoff.reset()
        laptopQuit = false
        scanFoundNothing = false
        certMismatchPending = false
        unreachableSince = null
        cancel(retryTimer, releaseTimer, unreachableStopTimer, scanTimer)
        retryTimer = null; releaseTimer = null; unreachableStopTimer = null; scanTimer = null
        stopScanning()
        sentState = null
        reconcile()
    }

    /** Connection [connectionId] ended. Events of older connections are ignored. */
    fun onConnectionClosed(connectionId: Long, info: CloseInfo) = dispatch {
        if (phase != Phase.RUNNING || connectionId != this.connectionId || !(connecting || welcomed)) return@dispatch
        val wasWelcomed = welcomed
        welcomed = false
        connecting = false
        sentState = null
        if (info.code != null) lastCloseCode = info.code
        val action = CloseAction.of(info)
        emit(Effect.Log(describe(info, action)))
        when (action) {
            CloseAction.FORGET_PAIRING -> {
                finish(Status.PAIR_AGAIN, StopReason.PAIR_AGAIN, forgetPairing = true)
                return@dispatch
            }
            CloseAction.REPLACED -> {
                finish(Status.REPLACED, StopReason.REPLACED)
                return@dispatch
            }
            CloseAction.BUSY -> enterBusy()
            CloseAction.CERTIFICATE_CHANGED -> {
                // Maybe another device now has the old address: look for the pinned
                // certificate elsewhere once. If it isn't found, stop (never accept a new one).
                certMismatchPending = true
                beginUnreachable(graceAllowed = wasWelcomed, fresh = false)
                cancel(retryTimer, scanTimer)
                retryTimer = null; scanTimer = null
                if (!scanning) startScan()
            }
            CloseAction.LAPTOP_QUIT -> {
                laptopQuit = true
                beginUnreachable(graceAllowed = wasWelcomed, fresh = false)
                scheduleRetry(Backoff.LAPTOP_QUIT_RETRY_MS)
                // Its address hasn't changed because it quit: scan only later, in case it moved.
                if (!scanning && scanTimer == null) scheduleScan(discoveryBackoff.next())
            }
            CloseAction.PROTOCOL_PROBLEM -> {
                beginUnreachable(graceAllowed = wasWelcomed, fresh = false)
                scheduleRetry(nextRetryDelay())
            }
            CloseAction.RETRY -> {
                beginUnreachable(graceAllowed = wasWelcomed, fresh = false)
                scheduleRetry(nextRetryDelay())
                // A network-level failure: the laptop may have a new address. Scan now (first
                // failure) and then with the discovery backoff. Not after an HTTP refusal or a
                // welcome timeout: the pinned laptop answered at the saved address then.
                val networkFailure = info.failure != null && info.failure != CloseFailure.HTTP_REFUSED &&
                    info.failure != CloseFailure.WELCOME_TIMEOUT
                if (networkFailure && !scanning && scanTimer == null) startScan()
            }
        }
        reconcile()
    }

    /**
     * Scan [scanId] finished: [found] is the host with the pinned certificate, or null;
     * [interfaceName] is the interface it was found on (passed on in [Effect.HostChanged]).
     */
    fun onDiscoveryResult(scanId: Long, found: Ipv4?, interfaceName: String? = null) = dispatch {
        if (phase != Phase.RUNNING || scanId != this.scanId || !scanning) return@dispatch
        scanning = false
        if (welcomed || busy) return@dispatch
        if (found != null) {
            scanFoundNothing = false
            certMismatchPending = false
            if (found != host) {
                host = found
                emit(Effect.HostChanged(found, interfaceName))
                emit(Effect.Log("Found PhoneCam on the laptop at a new address."))
                connectNow()
            } else if (!connecting) {
                connectNow()
            }
        } else {
            scanFoundNothing = true
            if (certMismatchPending) {
                finish(Status.CERT_CHANGED, StopReason.CERTIFICATE_CHANGED)
                return@dispatch
            }
            scheduleScan(discoveryBackoff.next())
        }
        reconcile()
    }

    /**
     * The phone's networks changed (hotspot turned on, Wi-Fi joined): if the laptop isn't
     * connected, try again now instead of waiting for the backoff.
     */
    fun onNetworkChanged() = dispatch {
        if (phase != Phase.RUNNING || welcomed || busy || certMismatchPending) return@dispatch
        reconnectBackoff.reset()
        if (!connecting) connectNow()
        val last = lastScanStartedAt
        if (unreachableSince != null && !scanning && (last == null || clock.nowMs() - last >= config.minRescanGapMs)) {
            cancel(scanTimer)
            scanTimer = null
            startScan()
        }
        reconcile()
    }

    /** The pairing can't be used (the token couldn't be decrypted): forget it and stop. */
    fun onPairingUnavailable() = dispatch {
        if (phase == Phase.STOPPED) return@dispatch
        if (phase == Phase.IDLE) phase = Phase.RUNNING
        finish(Status.PAIR_AGAIN, StopReason.PAIR_AGAIN, forgetPairing = true)
    }

    // ------------------------------------------------------------------ internals

    private fun dispatch(block: () -> Unit) {
        queue.addLast(block)
        if (dispatching) return
        dispatching = true
        try {
            while (queue.isNotEmpty()) queue.removeFirst().invoke()
        } finally {
            dispatching = false
        }
    }

    private fun emit(effect: Effect) = effects(effect)

    private fun cancel(vararg timers: Cancellable?) = timers.forEach { it?.cancel() }

    private fun timer(delayMs: Long, block: () -> Unit): Cancellable =
        scheduler.schedule(delayMs) { dispatch { if (phase == Phase.RUNNING) block() } }

    /** Start (or, with [fresh], restart) the "laptop unreachable" clock and its timers. */
    private fun beginUnreachable(graceAllowed: Boolean, fresh: Boolean) {
        if (unreachableSince != null && !fresh) return
        unreachableSince = clock.nowMs()
        cameraGraceAllowed = graceAllowed
        cancel(releaseTimer)
        releaseTimer = timer(config.releaseCameraAfterMs) {
            releaseTimer = null
            reconcile()
        }
        restartUnreachableStopTimer()
    }

    /** The 30-minute "laptop not found" stop, counted from now. */
    private fun restartUnreachableStopTimer() {
        cancel(unreachableStopTimer)
        unreachableStopTimer = timer(config.stopAfterUnreachableMs) {
            unreachableStopTimer = null
            if (!welcomed && !busy) finish(Status.STOPPED, StopReason.LAPTOP_NOT_FOUND)
        }
    }

    private fun connectNow() {
        cancel(retryTimer)
        retryTimer = null
        if (!isHostAllowed(host)) {
            // The saved address isn't on an allowed network right now (hotspot off, other Wi-Fi).
            emit(Effect.Log("The saved laptop address isn't on this phone's hotspot or Wi-Fi right now."))
            connecting = false
            scheduleRetry(nextRetryDelay())
            if (!scanning && scanTimer == null) startScan()
            return
        }
        connectionId = ++nextId
        connecting = true
        welcomed = false
        sentState = null
        emit(Effect.Connect(connectionId, host, port))
    }

    /**
     * After the laptop said `bye`, keep retrying every 10 s until it welcomes us again (its
     * port is simply closed meanwhile); otherwise the 1, 2, 4, 8, 10 s backoff.
     */
    private fun nextRetryDelay(): Long = if (laptopQuit) Backoff.LAPTOP_QUIT_RETRY_MS else reconnectBackoff.next()

    private fun scheduleRetry(delayMs: Long) {
        cancel(retryTimer)
        retryTimer = timer(delayMs) {
            retryTimer = null
            if (!welcomed && !connecting && !busy && !certMismatchPending) connectNow()
            reconcile()
        }
    }

    private fun startScan() {
        cancel(scanTimer)
        scanTimer = null
        scanning = true
        lastScanStartedAt = clock.nowMs()
        emit(Effect.StartDiscovery(++scanId, host, port))
    }

    private fun scheduleScan(delayMs: Long) {
        cancel(scanTimer)
        scanTimer = timer(delayMs) {
            scanTimer = null
            if (!welcomed && !busy && !scanning) startScan()
            reconcile()
        }
    }

    private fun stopScanning() {
        if (scanning) {
            scanning = false
            emit(Effect.StopDiscovery)
        }
    }

    private fun enterBusy() {
        busy = true
        cancel(retryTimer, scanTimer, releaseTimer, unreachableStopTimer)
        retryTimer = null; scanTimer = null; releaseTimer = null; unreachableStopTimer = null
        unreachableSince = null
        laptopQuit = false
        stopScanning()
        emit(Effect.Disconnect)
        cancel(busyStopTimer)
        busyStopTimer = timer(config.stopAfterBusyMs) {
            busyStopTimer = null
            if (busy) finish(Status.STOPPED, StopReason.BUSY_TIMEOUT)
        }
    }

    private fun leaveBusy() {
        busy = false
        cancel(busyStopTimer)
        busyStopTimer = null
    }

    /** Release everything, then ask the service to stop. Nothing happens afterwards. */
    private fun finish(status: Status, reason: StopReason, forgetPairing: Boolean = false) {
        if (phase == Phase.STOPPED) return
        cancel(retryTimer, releaseTimer, unreachableStopTimer, busyStopTimer, scanTimer)
        retryTimer = null; releaseTimer = null; unreachableStopTimer = null; busyStopTimer = null; scanTimer = null
        stopScanning()
        if (welcomed && sentState?.first == true) emit(Effect.SendState(false, cameraLabel))
        emit(Effect.Disconnect)
        welcomed = false
        connecting = false
        if (cameraBound) {
            cameraBound = false
            emit(Effect.UnbindCamera)
        }
        if (forgetPairing) emit(Effect.ForgetPairing)
        phase = Phase.STOPPED
        terminalStatus = status
        stopReason = reason
        emitStatusIfChanged()
        emit(Effect.StopService(reason))
    }

    private fun graceActive(): Boolean {
        val since = unreachableSince ?: return false
        return cameraGraceAllowed && clock.nowMs() - since < config.releaseCameraAfterMs
    }

    private fun wantCameraBound(): Boolean =
        !userPaused && cameraBlock == null && !busy && (welcomed || graceActive())

    /** Bring camera, laptop state and status in line with the current state. */
    private fun reconcile() {
        if (phase != Phase.RUNNING) return
        val want = wantCameraBound()
        // Every (re)bind or unbind starts the camera's state over; the app resets its
        // BlackFrameDetector on BindCamera, so the black state is forgotten here too.
        if (want && !cameraBound) {
            cameraBound = true
            camera = CameraCondition.CLOSED
            blackFrames = false
            boundFormat = format
            emit(Effect.BindCamera(format))
        } else if (!want && cameraBound) {
            cameraBound = false
            camera = CameraCondition.CLOSED
            blackFrames = false
            boundFormat = null
            emit(Effect.UnbindCamera)
        } else if (want && cameraBound && !sameCameraFormat(boundFormat, format)) {
            // The laptop asked for another size or frame rate: reopen with matching settings.
            camera = CameraCondition.CLOSED
            blackFrames = false
            boundFormat = format
            emit(Effect.BindCamera(format))
        }
        if (welcomed) {
            val live = cameraBound && camera == CameraCondition.OPEN && !blackFrames
            val desired = live to cameraLabel
            if (sentState != desired) {
                sentState = desired
                emit(Effect.SendState(live, cameraLabel))
            }
        }
        emitStatusIfChanged()
    }

    private fun sameCameraFormat(a: VideoFormat?, b: VideoFormat): Boolean =
        a != null && a.width == b.width && a.height == b.height && a.fps == b.fps

    private fun emitStatusIfChanged() {
        val model = buildStatus()
        if (model != lastStatus) {
            lastStatus = model
            emit(Effect.ShowStatus(model))
        }
    }

    private fun buildStatus(): StatusModel = StatusModel(
        status = computeStatus(),
        laptopName = laptopName,
        userPaused = userPaused,
        stopReason = stopReason,
        lastCloseCode = lastCloseCode,
    )

    private fun computeStatus(): Status {
        if (phase == Phase.STOPPED) return terminalStatus
        if (phase == Phase.IDLE) return Status.CONNECTING
        if (busy) return Status.BUSY
        when (cameraBlock) {
            CameraCondition.DO_NOT_DISTURB -> return Status.DND_BLOCKED
            CameraCondition.DISABLED -> return Status.CAMERA_BLOCKED
            else -> Unit
        }
        if (!welcomed) {
            val since = unreachableSince
            return when {
                laptopQuit -> Status.LAPTOP_QUIT
                since != null && clock.nowMs() - since >= config.releaseCameraAfterMs ->
                    if (scanFoundNothing) Status.LAPTOP_NOT_FOUND else Status.WAITING_FOR_LAPTOP
                else -> Status.CONNECTING
            }
        }
        if (userPaused) return Status.USER_PAUSED
        if (!cameraBound) return Status.CAMERA_STARTING
        return when (camera) {
            CameraCondition.OPEN -> if (blackFrames) Status.CAMERA_TOGGLE_OFF else Status.STREAMING
            CameraCondition.IN_USE_BY_OTHER_APP -> Status.CAMERA_IN_USE
            CameraCondition.RECOVERABLE_ERROR -> Status.CAMERA_RETRYING
            else -> Status.CAMERA_STARTING
        }
    }

    private fun retryDelayPreview(): Long = if (laptopQuit) Backoff.LAPTOP_QUIT_RETRY_MS else reconnectBackoff.peek()

    private fun describe(info: CloseInfo, action: CloseAction): String {
        val how = when {
            info.code != null -> "closed by the laptop (code ${info.code})"
            info.failure == CloseFailure.HTTP_REFUSED -> "refused by the laptop (HTTP ${info.httpStatus})"
            info.failure != null -> "lost (${info.failure.name.lowercase()})"
            else -> "lost"
        }
        val then = when (action) {
            CloseAction.FORGET_PAIRING -> "the laptop no longer knows this phone; pair again"
            CloseAction.REPLACED -> "another PhoneCam session took over"
            CloseAction.BUSY -> "another phone is sending video; not retrying"
            CloseAction.LAPTOP_QUIT -> "PhoneCam on the laptop quit; retrying every 10 s"
            CloseAction.PROTOCOL_PROBLEM -> "protocol problem; retrying in ${retryDelayPreview() / 1000} s"
            CloseAction.CERTIFICATE_CHANGED -> "the laptop's certificate is not the paired one"
            CloseAction.RETRY -> "retrying in ${retryDelayPreview() / 1000} s"
        }
        return "Connection $how: $then."
    }
}
