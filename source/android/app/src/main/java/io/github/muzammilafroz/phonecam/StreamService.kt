package io.github.muzammilafroz.phonecam

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Binder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.util.Log
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleService
import androidx.lifecycle.LiveData
import androidx.lifecycle.MutableLiveData
import io.github.muzammilafroz.phonecam.camera.CameraPipeline
import io.github.muzammilafroz.phonecam.core.Cancellable
import io.github.muzammilafroz.phonecam.core.Clock
import io.github.muzammilafroz.phonecam.core.control.CameraCondition
import io.github.muzammilafroz.phonecam.core.control.Effect
import io.github.muzammilafroz.phonecam.core.control.NotificationGate
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StatusModel
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.core.control.StreamController
import io.github.muzammilafroz.phonecam.core.net.AddressCheck
import io.github.muzammilafroz.phonecam.core.net.Discovery
import io.github.muzammilafroz.phonecam.core.net.ProductionAddressPolicy
import io.github.muzammilafroz.phonecam.core.net.ScanCancellation
import io.github.muzammilafroz.phonecam.core.net.ScanMatch
import io.github.muzammilafroz.phonecam.core.pairing.DeviceName
import io.github.muzammilafroz.phonecam.core.protocol.CloseFailure
import io.github.muzammilafroz.phonecam.core.protocol.CloseInfo
import io.github.muzammilafroz.phonecam.core.protocol.ServerMessage
import io.github.muzammilafroz.phonecam.core.stream.BlackFrameDetector
import io.github.muzammilafroz.phonecam.core.stream.PhoneCamClient
import io.github.muzammilafroz.phonecam.net.LocalNetworks
import io.github.muzammilafroz.phonecam.service.MainThreadScheduler
import io.github.muzammilafroz.phonecam.service.PreviewListener
import io.github.muzammilafroz.phonecam.service.StartProblem
import io.github.muzammilafroz.phonecam.service.StatusText
import io.github.muzammilafroz.phonecam.service.StreamControl
import io.github.muzammilafroz.phonecam.service.StreamNotifications
import io.github.muzammilafroz.phonecam.service.StreamStats
import io.github.muzammilafroz.phonecam.service.StreamUiState
import io.github.muzammilafroz.phonecam.storage.CameraFacing
import io.github.muzammilafroz.phonecam.storage.PhoneCamStore
import io.github.muzammilafroz.phonecam.storage.SettingsCodec
import io.github.muzammilafroz.phonecam.storage.StreamSettings
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import kotlin.math.roundToInt

/**
 * The camera foreground service (brief 3, 5.2): owns CameraX ([CameraPipeline]), the encoder,
 * the connection to the laptop (core `PhoneCamClient`), reconnects and discovery (core
 * `StreamController` + `Discovery`), the wake lock and the notification.
 *
 * Rules it follows (brief 3.2, context.md):
 * - Started ONLY by [start] from the visible activity after a user action. `onStartCommand`
 *   calls `startForeground` FIRST (type camera on API 30+), then begins the session. Anything
 *   other than that explicit start, when no session runs, stops the service at once; it
 *   returns START_NOT_STICKY, so it is never restarted by the system.
 * - While paused or waiting it never calls `stopForeground` or changes its type: "release the
 *   camera" only unbinds the CameraX use cases, and the running camera FGS is what lets
 *   CameraX reopen the camera later from the background. The notification is updated with
 *   `notify(sameId)`.
 * - All networking (connection, pairing-free reconnects, discovery) happens while the FGS runs,
 *   and all of it is cancelled before the service stops.
 *
 * Threading: everything here runs on the main thread (the StreamController's effects, the
 * client's listener callbacks and timers, CameraX binding); the analyzer, encoder, discovery
 * and shutdown work run on their own threads and come back through the session's scheduler.
 *
 * The activity binds to it ([LocalBinder], flags 0 so binding never creates it) for
 * [StreamControl], and observes [state] (process-wide, so it also shows how the last session
 * ended after the service is gone).
 */
class StreamService : LifecycleService() {

    /** The local binder: `(binder as StreamService.LocalBinder).control`. */
    inner class LocalBinder : Binder() {
        val control: StreamControl get() = controlImpl
    }

    private lateinit var store: PhoneCamStore
    private lateinit var networks: LocalNetworks
    private lateinit var notifications: StreamNotifications
    private lateinit var camera: CameraPipeline
    private lateinit var wakeLock: PowerManager.WakeLock
    private lateinit var deviceName: String
    private lateinit var userAgent: String

    private val policy = ProductionAddressPolicy()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val binder = LocalBinder()

    /** Closes finished sessions' sockets off the main thread (bounded: ~0.5 s each). */
    private val shutdownExecutor: ExecutorService = Executors.newSingleThreadExecutor { r -> Thread(r, "PhoneCam-shutdown") }

    private var settings = StreamSettings()
    private var session: Session? = null
    private var sessionsShuttingDown = 0
    private var lastStartId = 0
    private var destroyed = false
    private var networksStarted = false
    private var wakeLockAcquiredAt = 0L

    @Volatile
    private var previewListener: PreviewListener? = null

    // ------------------------------------------------------------------ service lifecycle

    override fun onCreate() {
        super.onCreate()
        store = PhoneCamStore(this)
        networks = LocalNetworks(this)
        notifications = StreamNotifications(this)
        notifications.createChannels()
        camera = CameraPipeline(this, this, cameraListener)
        camera.init() // CameraX loads in the background meanwhile
        val power = getSystemService(PowerManager::class.java)
        wakeLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG).apply { setReferenceCounted(false) }
        deviceName = DeviceName.forLaptop(
            Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME),
            Build.MANUFACTURER.orEmpty(),
            Build.MODEL.orEmpty(),
        )
        userAgent = DeviceName.userAgent(BuildConfig.VERSION_NAME, Build.VERSION.RELEASE.orEmpty(), Build.MODEL.orEmpty())
        settings = store.settings
    }

    override fun onBind(intent: Intent): IBinder {
        super.onBind(intent)
        return binder
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        super.onStartCommand(intent, flags, startId)
        lastStartId = startId
        val action = intent?.action
        if (action == ACTION_START) {
            handleStart()
            return START_NOT_STICKY
        }
        val s = session
        if (s == null) {
            // A fresh instance (the system or a stale notification action after the process
            // died) or a late action after the session ended: never continue without the
            // user's explicit Start (it couldn't use the camera from the background anyway).
            if (sessionsShuttingDown == 0) stopSelfResult(startId)
            return START_NOT_STICKY
        }
        when (action) {
            ACTION_PAUSE -> s.controller.pause()
            ACTION_RESUME -> s.controller.resume()
            ACTION_SWITCH_CAMERA -> switchCamera()
            ACTION_STOP -> s.controller.stop()
            ACTION_NOTIFICATION_DISMISSED -> s.gate.onDismissed()
            else -> Unit
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        destroyed = true
        session?.let { s ->
            // Not the normal path (sessions end through StopService first), but never leave
            // the activity showing a session that no longer exists.
            s.abandon()
            session = null
            publish((liveState.value ?: StreamUiState.IDLE).copy(running = false, status = Status.STOPPED, stats = null, zoom = null))
        }
        isSessionRunning = false
        previewListener = null
        camera.shutdown()
        stopNetworks()
        releaseWakeLock()
        shutdownExecutor.shutdown() // lets queued socket shutdowns finish
        super.onDestroy()
    }

    // ------------------------------------------------------------------ starting

    private fun handleStart() {
        val cameraGranted = hasCameraPermission()
        // startForeground FIRST (the system's deadline is a few seconds). It is called even when
        // CAMERA is missing: a service started with startForegroundService() that stops before
        // calling startForeground() crashes the app. On Android 14+ the call then throws a
        // SecurityException (caught below); on older versions it succeeds and we stop at once.
        val s = session
        val text = s?.statusLine() ?: getString(R.string.status_connecting)
        val notification = notifications.ongoing(text, userPaused = s?.model?.userPaused == true, canSwitchCamera = camera.canSwitchCamera())
        try {
            ServiceCompat.startForeground(
                this,
                StreamNotifications.ID_ONGOING,
                notification,
                if (Build.VERSION.SDK_INT >= 30) ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA else 0,
            )
        } catch (e: RuntimeException) {
            // SecurityException (no camera access / not visible) or, on Android 12+,
            // ForegroundServiceStartNotAllowedException (an IllegalStateException).
            if (e !is SecurityException && e !is IllegalStateException) throw e
            Log.w(TAG, "Android didn't allow the camera service (${e.javaClass.simpleName}).")
            failStart(if (cameraGranted) StartProblem.FOREGROUND_NOT_ALLOWED else StartProblem.NO_CAMERA_PERMISSION)
            return
        }
        if (!cameraGranted) {
            // "Only this time" permissions end with the session: checked at every Start.
            if (s != null) s.controller.stop()
            failStart(StartProblem.NO_CAMERA_PERMISSION)
            return
        }
        if (s != null) {
            // Start while running: clears a pause, a camera block or "busy", reconnects.
            notifications.cancelAlert()
            s.controller.start()
            return
        }
        val pairing = store.pairing()
        if (pairing == null || !store.hasToken()) {
            failStart(StartProblem.NOT_PAIRED)
            return
        }
        // Decrypted once per session; the reconnects use it from memory, so a keystore hiccup
        // during a long session can never end it or cost the pairing.
        val token = when (val read = store.readToken()) {
            is PhoneCamStore.TokenRead.Available -> read.token
            PhoneCamStore.TokenRead.TryLater -> {
                // The keystore failed, maybe only for now: keep the pairing, let the user retry.
                failStart(StartProblem.PAIRING_UNREADABLE_NOW)
                return
            }
            PhoneCamStore.TokenRead.Unreadable, PhoneCamStore.TokenRead.Missing -> {
                // The key was invalidated or the data restored from elsewhere: pair again.
                store.forgetPairing()
                failStart(StartProblem.NOT_PAIRED, status = Status.PAIR_AGAIN, stopReason = StopReason.PAIR_AGAIN)
                return
            }
        }
        beginSession(pairing, token)
    }

    /** A Start that didn't become a session: report it and stop (if nothing else runs). */
    private fun failStart(problem: StartProblem, status: Status? = null, stopReason: StopReason? = null) {
        if (session == null) {
            publish(
                StreamUiState(
                    running = false,
                    status = status ?: state.value?.status,
                    laptopName = store.pairing()?.laptopName,
                    stopReason = stopReason,
                    startProblem = problem,
                    cameraFacing = settings.camera,
                    cameraLabel = labelFor(settings.camera),
                    canSwitchCamera = camera.canSwitchCamera(),
                    cameraToggleSupported = camera.cameraToggleSupported,
                ),
            )
            if (sessionsShuttingDown == 0) {
                ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
                stopSelfResult(lastStartId)
            }
        } else {
            publish(buildState().copy(startProblem = problem))
        }
    }

    private fun beginSession(pairing: PhoneCamStore.Pairing, token: String) {
        settings = store.settings
        val s = Session(pairing, token)
        session = s
        isSessionRunning = true
        store.sessionActive = true
        store.lastStopReason = null
        notifications.cancelAlert()
        startNetworks()
        s.begin()
    }

    private fun hasCameraPermission(): Boolean =
        ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    // ------------------------------------------------------------------ settings and commands

    private fun applySettings(newSettings: StreamSettings) {
        val clean = newSettings.copy(zoom = SettingsCodec.clampZoom(newSettings.zoom))
        val old = settings
        settings = clean
        store.settings = clean
        camera.updateSettings(clean)
        session?.let { s ->
            s.client.qualityPreset = clean.quality
            if (clean.camera != old.camera) s.onCameraChosen(clean.camera)
        }
        publish(buildState())
    }

    private fun switchCamera() {
        val other = settings.camera.other
        if (camera.hasCamera(other) == false) return // only one camera
        applySettings(settings.copy(camera = other))
    }

    private fun labelFor(facing: CameraFacing): String =
        getString(if (facing == CameraFacing.FRONT) R.string.camera_label_front else R.string.camera_label_back)

    private val controlImpl = object : StreamControl {
        override val state: LiveData<StreamUiState> get() = liveState
        override fun pause() { session?.controller?.pause() }
        override fun resume() { session?.controller?.resume() }
        override fun stop() { session?.controller?.stop() }
        override fun reconnect() { session?.controller?.reconnect() }
        override fun switchCamera() = this@StreamService.switchCamera()
        override fun applySettings(settings: StreamSettings) = this@StreamService.applySettings(settings)
        override fun setZoom(linear: Float) = applySettings(settings.copy(zoom = linear))
        override fun setPreviewListener(listener: PreviewListener?) {
            previewListener = listener
        }
    }

    // ------------------------------------------------------------------ camera events

    private val cameraListener = object : CameraPipeline.Listener {
        override fun onCameraCondition(condition: CameraCondition) {
            session?.controller?.onCameraCondition(condition)
        }

        override fun onBlackFrames(change: BlackFrameDetector.Change) {
            val condition = if (change == BlackFrameDetector.Change.BLACK) CameraCondition.QS_TOGGLE_BLACK else CameraCondition.FRAMES_NORMAL
            session?.controller?.onCameraCondition(condition)
        }

        override fun onCameraBound(facing: CameraFacing) {
            val s = session ?: return
            // Every bind resets the black-frame detector, so the controller must forget the
            // black state too (it does so itself for its own BindCamera; this covers the rebinds
            // the pipeline does on its own, e.g. Switch camera). The detector reports BLACK
            // again after ~2 s if the Quick Settings switch is still off.
            s.controller.onCameraCondition(CameraCondition.FRAMES_NORMAL)
            s.onCameraChosen(facing)
        }

        override fun onCameraInfoChanged() {
            if (session != null) publish(buildState())
        }
    }

    // ------------------------------------------------------------------ shared helpers

    private fun startNetworks() {
        if (networksStarted) return
        networksStarted = true
        networks.start { session?.controller?.onNetworkChanged() }
    }

    private fun stopNetworks() {
        if (!networksStarted) return
        networksStarted = false
        networks.stop()
    }

    /**
     * Held for the whole session (brief 3.6: while connected or reconnecting), including the
     * "another phone is sending" state: its 30-minute stop timer runs on the main thread's
     * uptime clock, which stands still while the CPU sleeps, so without the lock "stop after
     * 30 minutes" could take hours of real time (camera service and notification up all
     * along). That state ends after 30 minutes anyway. Acquired with a timeout (renewed by the
     * session's 1 s tick) so a bug can never keep the CPU awake for good; released when the
     * session ends.
     */
    private fun holdWakeLock() {
        val now = SystemClock.elapsedRealtime()
        if (!wakeLock.isHeld || now - wakeLockAcquiredAt >= WAKE_LOCK_RENEW_MS) {
            wakeLock.acquire(WAKE_LOCK_TIMEOUT_MS)
            wakeLockAcquiredAt = now
        }
    }

    private fun releaseWakeLock() {
        if (::wakeLock.isInitialized && wakeLock.isHeld) wakeLock.release()
    }

    private fun publish(value: StreamUiState) {
        if (liveState.value != value) liveState.value = value
    }

    /** The UI state of the running session (or the idle state). */
    private fun buildState(): StreamUiState {
        val s = session ?: return (liveState.value ?: StreamUiState.IDLE).copy(
            cameraFacing = settings.camera,
            cameraLabel = labelFor(settings.camera),
            canSwitchCamera = camera.canSwitchCamera(),
            cameraToggleSupported = camera.cameraToggleSupported,
        )
        val model = s.model
        val clientStats = s.client.stats()
        val stats = if (clientStats.welcomed) {
            val (effective, target, encodeMs) = camera.pacing()
            StreamStats(
                ackedFps = clientStats.ackedFps,
                effectiveFps = effective,
                targetFps = target,
                jpegQuality = clientStats.jpegQuality,
                encodeMs = encodeMs,
                ackLatencyMs = clientStats.averageAckMs,
            )
        } else {
            null
        }
        return StreamUiState(
            running = true,
            status = model.status,
            laptopName = model.laptopName,
            userPaused = model.userPaused,
            stopReason = null,
            startProblem = null,
            lastCloseCode = model.lastCloseCode,
            cameraFacing = s.cameraFacing,
            cameraLabel = s.cameraLabel,
            canSwitchCamera = camera.canSwitchCamera(),
            zoom = camera.zoomInfo(),
            stats = stats,
            cameraToggleSupported = camera.cameraToggleSupported,
        )
    }

    /** A finished session's sockets are closed: stop the service unless a new one began. */
    private fun onSessionShutDown() {
        sessionsShuttingDown--
        if (destroyed || session != null || sessionsShuttingDown > 0) return
        stopSelfResult(lastStartId)
    }

    // ------------------------------------------------------------------ one streaming session

    /**
     * One run from Start to the final StopService: the controller, the client, discovery and
     * the timers. Everything is created at Start and cancelled in [finish].
     *
     * [token] was decrypted at Start (never logged; it lives only as long as the session).
     */
    private inner class Session(private val pairing: PhoneCamStore.Pairing, private val token: String) : CameraPipeline.FrameSink {
        val scheduler = MainThreadScheduler()
        val client = PhoneCamClient(scheduler, Clock.MONOTONIC, null, settings.quality)
        val gate = NotificationGate()
        private val discovery: ExecutorService = Executors.newSingleThreadExecutor { r -> Thread(r, "PhoneCam-discovery") }
        private var scan: ScanCancellation? = null
        private var tickTimer: Cancellable? = null
        private var finished = false
        private var lastPreviewAt = 0L // encoder thread only

        var cameraFacing: CameraFacing = settings.camera
            private set
        var cameraLabel: String = labelFor(settings.camera)
            private set
        var model = StatusModel(Status.CONNECTING, pairing.laptopName, userPaused = false)
            private set

        val controller = StreamController(
            StreamController.Config(
                host = pairing.host,
                port = pairing.port,
                laptopName = pairing.laptopName,
                format = store.lastFormat,
                cameraLabel = cameraLabel,
            ),
            scheduler,
            Clock.MONOTONIC,
            isHostAllowed = { host -> policy.check(host, networks.interfaces()) is AddressCheck.Allowed },
            effects = { effect -> execute(effect) },
        )

        fun begin() {
            publish(buildState())
            tick()
            controller.start()
        }

        fun statusLine(): String {
            // No ack yet right after the stream starts: "Sending camera to <laptop>", never "· 0 fps".
            val fps = if (model.status == Status.STREAMING) client.stats().ackedFps.roundToInt().takeIf { it > 0 } else null
            return StatusText.line(resources, model.status, model.laptopName, fps, camera.cameraToggleSupported)
        }

        /** The camera in use changed (Switch camera, a setting, or a fallback to the only camera). */
        fun onCameraChosen(facing: CameraFacing) {
            if (finished || facing == cameraFacing) return
            cameraFacing = facing
            cameraLabel = labelFor(facing)
            controller.onCameraSwitched(cameraLabel)
        }

        // -------------------------------------------------- effects (main thread, in order)

        private fun execute(effect: Effect) {
            if (finished) return
            when (effect) {
                is Effect.BindCamera -> {
                    camera.frameSink = this
                    camera.bind(effect.format, settings)
                }
                Effect.UnbindCamera -> camera.unbind()
                is Effect.Connect -> connect(effect)
                Effect.Disconnect -> client.close()
                is Effect.StartDiscovery -> startDiscovery(effect)
                Effect.StopDiscovery -> stopDiscovery()
                is Effect.SendState -> client.sendState(effect.live, effect.cameraLabel)
                is Effect.HostChanged -> store.updateHost(effect.host, effect.interfaceName)
                Effect.ForgetPairing -> store.forgetPairing()
                is Effect.ShowStatus -> onStatus(effect.model)
                is Effect.StopService -> finish(effect.reason)
                is Effect.Log -> Log.i(TAG, effect.message) // never contains secrets or addresses
            }
        }

        private fun connect(effect: Effect.Connect) {
            try {
                client.connect(
                    effect.host,
                    effect.port,
                    pairing.pin,
                    token,
                    deviceName,
                    userAgent,
                    ConnectionListener(effect.connectionId),
                    networks.socketFactoryForHost(effect.host, policy),
                )
            } catch (e: IllegalArgumentException) {
                Log.w(TAG, "Couldn't open the connection (${e.javaClass.simpleName}).")
                controller.onConnectionClosed(effect.connectionId, CloseInfo(generation = 0, code = null, failure = CloseFailure.NETWORK))
            }
        }

        /** Forwards one connection's events to the controller, tagged with ITS connection id. */
        private inner class ConnectionListener(private val connectionId: Long) : PhoneCamClient.Listener {
            override fun onWelcome(generation: Long, welcome: ServerMessage.Welcome) {
                if (finished) return
                camera.setLaptopFps(welcome.format.fps)
                store.lastFormat = welcome.format
                store.updateLaptopName(welcome.laptop)
                controller.onWelcome(connectionId, welcome)
            }

            override fun onClosed(info: CloseInfo) {
                if (!finished) controller.onConnectionClosed(connectionId, info)
            }
        }

        private fun startDiscovery(effect: Effect.StartDiscovery) {
            scan?.cancel()
            val cancel = ScanCancellation()
            scan = cancel
            // The interface where the laptop was last found may have changed (HostChanged).
            val latest = store.pairing()
            val lastInterface = latest?.interfaceName ?: pairing.interfaceName
            val pairedOnWifi = latest?.pairedOnWifi ?: pairing.pairedOnWifi
            val pin = pairing.pin
            val report = { found: ScanMatch? ->
                scheduler.execute {
                    if (!finished && !cancel.isCancelled) controller.onDiscoveryResult(effect.scanId, found?.host, found?.iface?.name)
                }
            }
            try {
                discovery.execute {
                    val match = try {
                        val groups = Discovery.candidatesFor(networks.interfaces(), policy, lastInterface, effect.lastHost, pairedOnWifi)
                        Discovery.scanGroups(
                            groups,
                            effect.port,
                            pin,
                            socketFactoryFor = { iface -> networks.socketFactoryFor(iface) },
                            cancel = cancel,
                        )
                    } catch (e: RuntimeException) {
                        Log.w(TAG, "The search for the laptop failed (${e.javaClass.simpleName}).")
                        null
                    }
                    report(match)
                }
            } catch (_: RejectedExecutionException) {
                report(null)
            }
        }

        private fun stopDiscovery() {
            scan?.cancel() // also closes the probes' sockets
            scan = null
        }

        private fun onStatus(newModel: StatusModel) {
            model = newModel
            // The final status arrives right before StopService: finish() publishes it, and the
            // ongoing notification must not flash "Stopped" before it goes away.
            if (!controller.isRunning) return
            if (newModel.status == Status.STREAMING && !store.firstStreamDone) store.firstStreamDone = true
            holdWakeLock()
            publish(buildState())
            refreshNotification()
        }

        /** Re-posts the notification when the gate allows (status change, or fps every ≥3 s). */
        private fun refreshNotification() {
            val text = statusLine()
            if (!gate.shouldPost(model, text)) return
            notifications.postOngoing(notifications.ongoing(text, model.userPaused, camera.canSwitchCamera()))
        }

        /** Once a second: the UI's numbers, the notification's fps, the wake lock's renewal. */
        private fun tick() {
            if (finished) return
            publish(buildState())
            refreshNotification()
            holdWakeLock()
            tickTimer = scheduler.schedule(TICK_MS) { tick() }
        }

        // -------------------------------------------------- frames (analyzer/encoder threads)

        override fun readyForFrame(): Boolean = client.canSendFrameNow()

        override fun jpegQuality(): Int = client.jpegQuality

        override fun onJpeg(jpeg: ByteArray, length: Int) {
            if (!client.sendFrame(jpeg, length)) return
            if (previewListener == null) return
            val now = SystemClock.elapsedRealtime()
            if (now - lastPreviewAt < PREVIEW_INTERVAL_MS) return
            lastPreviewAt = now
            val copy = jpeg.copyOf(length)
            mainHandler.post { previewListener?.onPreviewFrame(copy) }
        }

        // -------------------------------------------------- the end

        /**
         * The controller's StopService: everything else was already released by its earlier
         * effects. Cancel what is left, record how it ended, post the alert, close the sockets
         * in the background, then stop the service.
         */
        private fun finish(reason: StopReason) {
            if (finished) return
            release()
            store.lastStopReason = reason
            if (session === this) {
                session = null
                isSessionRunning = false
                stopNetworks()
                releaseWakeLock()
            }
            publish(
                StreamUiState(
                    running = false,
                    status = model.status,
                    laptopName = model.laptopName,
                    userPaused = false,
                    stopReason = reason,
                    lastCloseCode = model.lastCloseCode,
                    cameraFacing = settings.camera,
                    cameraLabel = labelFor(settings.camera),
                    canSwitchCamera = camera.canSwitchCamera(),
                    cameraToggleSupported = camera.cameraToggleSupported,
                ),
            )
            // Leaving the foreground here is the clean end of the session (not a pause): the
            // ongoing notification goes away at once, then the alert (if any) is posted.
            ServiceCompat.stopForeground(this@StreamService, ServiceCompat.STOP_FOREGROUND_REMOVE)
            notifications.postAlert(reason)
            sessionsShuttingDown++
            try {
                shutdownExecutor.execute {
                    client.shutdown()
                    mainHandler.post { if (!destroyed) onSessionShutDown() }
                }
            } catch (_: RejectedExecutionException) {
                client.shutdown(0L)
                onSessionShutDown()
            }
        }

        /** The service is being destroyed while this session runs: drop everything now. */
        fun abandon() {
            if (finished) return
            release()
            try {
                shutdownExecutor.execute { client.shutdown(0L) }
            } catch (_: RejectedExecutionException) {
                client.shutdown(0L)
            }
        }

        private fun release() {
            finished = true
            tickTimer?.cancel()
            stopDiscovery()
            discovery.shutdownNow()
            if (camera.frameSink === this) camera.frameSink = null
            camera.unbind()
            scheduler.close()
            store.sessionActive = false
        }
    }

    companion object {
        /** Start (or re-start) streaming. Only [start] sends it. */
        const val ACTION_START = "io.github.muzammilafroz.phonecam.action.START"
        const val ACTION_PAUSE = "io.github.muzammilafroz.phonecam.action.PAUSE"
        const val ACTION_RESUME = "io.github.muzammilafroz.phonecam.action.RESUME"
        const val ACTION_SWITCH_CAMERA = "io.github.muzammilafroz.phonecam.action.SWITCH_CAMERA"
        const val ACTION_STOP = "io.github.muzammilafroz.phonecam.action.STOP"

        /** The notification's delete intent: the user swiped it away. */
        const val ACTION_NOTIFICATION_DISMISSED = "io.github.muzammilafroz.phonecam.action.NOTIFICATION_DISMISSED"

        /**
         * On the intent an end-of-session alert opens MainActivity with: the [StopReason] name
         * (e.g. "REPLACED": show Reconnect). Treat it as a hint only (the activity is exported).
         */
        const val EXTRA_STOP_REASON = "io.github.muzammilafroz.phonecam.extra.STOP_REASON"

        private const val TAG = "PhoneCamService"
        private const val WAKE_LOCK_TAG = "PhoneCam:stream"
        private const val WAKE_LOCK_TIMEOUT_MS = 10L * 60_000L
        private const val WAKE_LOCK_RENEW_MS = 5L * 60_000L
        private const val TICK_MS = 1_000L
        private const val PREVIEW_INTERVAL_MS = 200L

        private val liveState = MutableLiveData(StreamUiState.IDLE)

        /**
         * The live streaming state (process-wide, main thread). Observe it from the activity
         * whether or not the service runs: after a session ends it keeps the final state.
         */
        val state: LiveData<StreamUiState> get() = liveState

        /** True while a session runs in this process (for "stopped by the phone" detection). */
        @Volatile
        var isSessionRunning: Boolean = false
            private set

        /**
         * Forgets how the last session (or Start attempt) ended, so the screen stops showing it:
         * after a new pairing, after "Forget this laptop". Main thread; does nothing while a
         * session runs.
         */
        fun clearFinishedState() {
            if (isSessionRunning) return
            val current = liveState.value ?: return
            val cleared = StreamUiState.IDLE.copy(
                cameraFacing = current.cameraFacing,
                cameraLabel = current.cameraLabel,
                canSwitchCamera = current.canSwitchCamera,
                cameraToggleSupported = current.cameraToggleSupported,
            )
            if (current != cleared) liveState.value = cleared
        }

        /**
         * Starts streaming (or, while running, clears a pause/block/busy and reconnects). Call
         * it only from the VISIBLE activity right after the user's action (Start, or the
         * "start when I open the app" setting in onResume), after checking the CAMERA
         * permission. Returns null when the request was handed to Android, or
         * [StartProblem.FOREGROUND_NOT_ALLOWED] when Android refused it (watch [state] for
         * problems the service reports itself).
         */
        fun start(context: Context): StartProblem? {
            val intent = Intent(context, StreamService::class.java).setAction(ACTION_START)
            return try {
                ContextCompat.startForegroundService(context, intent)
                null
            } catch (e: IllegalStateException) {
                // ForegroundServiceStartNotAllowedException (Android 12+) is an
                // IllegalStateException; so is a background-start refusal on older versions.
                Log.w(TAG, "Android refused to start the service (${e.javaClass.simpleName}).")
                StartProblem.FOREGROUND_NOT_ALLOWED
            } catch (e: SecurityException) {
                Log.w(TAG, "Android refused to start the service (${e.javaClass.simpleName}).")
                StartProblem.FOREGROUND_NOT_ALLOWED
            }
        }
    }
}
