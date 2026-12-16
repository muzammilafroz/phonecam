package io.github.muzammilafroz.phonecam.service

import androidx.lifecycle.LiveData
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.storage.CameraFacing
import io.github.muzammilafroz.phonecam.storage.StreamSettings

/**
 * What the activity can do with a running [io.github.muzammilafroz.phonecam.StreamService]
 * through its local binder (`StreamService.LocalBinder.control`).
 *
 * Threading: call everything on the MAIN thread. Commands are ignored (harmless) when no
 * session runs, except [applySettings] and [setZoom], which always save.
 *
 * Starting is NOT here: a session starts only through `StreamService.start(context)` (a
 * foreground-service start from the visible activity, brief 3.2). Use that for every Start tap,
 * also while running (it clears a pause, a camera block or "busy" and reconnects).
 */
interface StreamControl {
    /** The live state; the same object as `StreamService.state` (main thread, never null). */
    val state: LiveData<StreamUiState>

    /** Pause: release the camera, keep the connection, tell the laptop "paused". */
    fun pause()

    /** Resume after [pause] (also clears a camera block: the user acted). */
    fun resume()

    /** Stop the session; the service stops and its notification goes away. */
    fun stop()

    /** Try the laptop again now (after "busy", "waiting for the laptop", …). */
    fun reconnect()

    /** Back ↔ front camera (no-op if the phone has only one). Saves the choice. */
    fun switchCamera()

    /**
     * Saves [settings] and applies them to the running stream at once: camera, rotation,
     * framing, flip, quality, frame rate and zoom. The "start when I open the app" choice is
     * just saved.
     */
    fun applySettings(settings: StreamSettings)

    /** Zoom slider (0..1, CameraX linear zoom): applied at once and saved. */
    fun setZoom(linear: Float)

    /**
     * Receive the latest JPEG sent to the laptop, at most about 5 per second, on the main
     * thread (a private copy: decode and downsample it yourself). Pass null to stop; set it only
     * while the preview is visible (encoding work is skipped when nobody listens).
     */
    fun setPreviewListener(listener: PreviewListener?)
}

/** See [StreamControl.setPreviewListener]. */
fun interface PreviewListener {
    fun onPreviewFrame(jpeg: ByteArray)
}

/** Why the last Start didn't begin a session. */
enum class StartProblem {
    /** Not paired (or the pairing record is unusable): pair first. */
    NOT_PAIRED,

    /** The CAMERA permission isn't granted (it is checked at every start: "Only this time"). */
    NO_CAMERA_PERMISSION,

    /**
     * Android refused the foreground service (the app wasn't visible, or the system blocked
     * it): "Open PhoneCam and tap Start again."
     */
    FOREGROUND_NOT_ALLOWED,

    /**
     * The phone's keystore couldn't decrypt the saved pairing just now (it may be busy): the
     * pairing is kept; "Tap Start sending to try again."
     */
    PAIRING_UNREADABLE_NOW,

    /**
     * The saved pairing can never be read again (the keystore key was invalidated, or the data
     * came from elsewhere). It has been deleted: "Pair again" (brief 5.2), without blaming the
     * laptop, which still knows this phone.
     */
    PAIRING_LOST,
}

/** Live numbers while streaming (brief 5.6 status line and diagnostics). */
data class StreamStats(
    /** Frames per second the laptop accepted recently (what the notification shows). */
    val ackedFps: Double,
    /** The rate frames are kept at (lowered automatically when encoding is slow). */
    val effectiveFps: Int,
    /** min(laptop fps, the user's choice). */
    val targetFps: Int,
    /** JPEG quality 0..100 now. */
    val jpegQuality: Int,
    /** Average encode time over the last ~2 s, or null. */
    val encodeMs: Double?,
    /** Average time from sending a frame to its ack, or null. */
    val ackLatencyMs: Double?,
)

/** The camera's zoom range ([minRatio]..[maxRatio]) and the current linear position 0..1. */
data class ZoomInfo(val minRatio: Float, val maxRatio: Float, val linear: Float) {
    /** False for a fixed-focal-length camera (hide or disable the slider). */
    val isZoomable: Boolean get() = maxRatio > minRatio
}

/**
 * Everything the activity shows about streaming: one immutable snapshot, published on the main
 * thread through `StreamService.state` whenever something changes (and about once a second
 * while a session runs, for the numbers).
 *
 * @property running a session is running (Start pressed, service up, not yet stopped).
 * @property status the core status while [running]; after the session ended, its final status
 *   (STOPPED, REPLACED, PAIR_AGAIN, …); null before the first session of this process.
 * @property laptopName the laptop's name (from `welcome`, else the pairing).
 * @property userPaused the user paused (drives Pause/Resume).
 * @property stopReason why the last session ended (null while running or before any).
 * @property startProblem why the last Start failed before a session began (null otherwise).
 * @property lastCloseCode the last WebSocket close code from the laptop (diagnostics).
 * @property cameraFacing the camera in use (or selected).
 * @property cameraLabel the label sent to the laptop ("Back camera" / "Front camera").
 * @property canSwitchCamera the phone has both a back and a front camera.
 * @property zoom the bound camera's zoom range, or null when no camera is bound.
 * @property stats live numbers while connected, else null.
 * @property cameraToggleSupported Android 12+ with a Quick Settings camera switch: mention it
 *   in the "Camera blocked" message.
 */
data class StreamUiState(
    val running: Boolean = false,
    val status: Status? = null,
    val laptopName: String? = null,
    val userPaused: Boolean = false,
    val stopReason: StopReason? = null,
    val startProblem: StartProblem? = null,
    val lastCloseCode: Int? = null,
    val cameraFacing: CameraFacing = CameraFacing.BACK,
    val cameraLabel: String = "",
    val canSwitchCamera: Boolean = false,
    val zoom: ZoomInfo? = null,
    val stats: StreamStats? = null,
    val cameraToggleSupported: Boolean = false,
) {
    companion object {
        /** No session yet in this process. */
        @JvmField
        val IDLE = StreamUiState()
    }
}
