package io.github.muzammilafroz.phonecam.ui

import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason
import io.github.muzammilafroz.phonecam.service.StartProblem
import io.github.muzammilafroz.phonecam.service.StatusText
import io.github.muzammilafroz.phonecam.service.StreamUiState
import kotlin.math.roundToInt

/**
 * What the status card of the main screen shows (brief 5.6): the status line, the big Start
 * sending / Stop (or Reconnect) button, Pause/Resume, the extra action next to the status
 * (Reconnect, Start again, App settings) and whether the pairing steps appear. Pure Kotlin
 * (unit-tested): the activity only turns the [Model] into views.
 */
object MainScreen {

    /**
     * @property paired a usable pairing and token are stored.
     * @property laptopName the paired laptop's name (store), used when the session hasn't said.
     * @property state the service's live state.
     * @property lastStopReason how the last session ended (store; survives the process).
     * @property localProblem why the activity's own last Start attempt failed.
     * @property cameraGranted the CAMERA permission is granted now (re-checked in onResume).
     * @property cameraPermanentlyDenied Android won't ask for the camera again ("Don't ask again").
     * @property pairingBusy a pairing is being checked or redeemed (Start waits for it).
     */
    data class Input(
        val paired: Boolean,
        val laptopName: String?,
        val state: StreamUiState,
        val lastStopReason: StopReason?,
        val localProblem: StartProblem? = null,
        val cameraGranted: Boolean = true,
        val cameraPermanentlyDenied: Boolean = false,
        val pairingBusy: Boolean = false,
    )

    /**
     * A line of text: either a session status (formatted by [StatusText.screenLine]: the brief
     * 5.6 wording, e.g. "Connected to <laptop> · 28 fps · quality 72%") or a plain message.
     * [Session.fps] and [Session.quality] are null while unknown (no ack yet: never "0 fps").
     */
    sealed interface Line {
        data class Session(
            val status: Status,
            val laptopName: String?,
            val fps: Int?,
            val cameraToggleSupported: Boolean,
            val quality: Int? = null,
        ) : Line
        data class Message(@StringRes val res: Int, val args: List<Any> = emptyList()) : Line
    }

    enum class Primary { START, RECONNECT, STOP }

    enum class Secondary {
        NONE,

        /** Try the laptop again now (the running session is waiting, busy, …). */
        RECONNECT,

        /** "Camera blocked: … tap Start" while the session runs: Start again clears the block. */
        START_AGAIN,

        /** The camera permission was refused for good: open the app's settings page. */
        CAMERA_SETTINGS,
    }

    data class Model(
        val status: Line,
        val showPrimary: Boolean,
        val primary: Primary,
        val primaryEnabled: Boolean,
        val secondary: Secondary,
        val showPause: Boolean,
        val pauseIsResume: Boolean,
        val showPreview: Boolean,
        val showPairingSteps: Boolean,
    )

    /** Statuses in which the laptop is connected, so Pause makes sense (brief 5.6). */
    private val CONNECTED = setOf(
        Status.CAMERA_STARTING,
        Status.STREAMING,
        Status.USER_PAUSED,
        Status.CAMERA_IN_USE,
        Status.CAMERA_RETRYING,
        Status.CAMERA_BLOCKED,
        Status.CAMERA_TOGGLE_OFF,
        Status.DND_BLOCKED,
    )

    /** Endings after which the big button offers Reconnect (brief 4.3: 4409 "with Reconnect"). */
    private val RECONNECT_AFTER = setOf(StopReason.REPLACED, StopReason.BUSY_TIMEOUT, StopReason.LAPTOP_NOT_FOUND)

    fun model(input: Input): Model {
        val state = input.state
        // A camera problem that the user has fixed since (e.g. allowed it in Settings) is gone.
        val problem = (input.localProblem ?: state.startProblem)
            ?.takeUnless { it == StartProblem.NO_CAMERA_PERMISSION && input.cameraGranted }
        return if (state.running) running(input, state, problem) else idle(input, state, problem)
    }

    private fun running(input: Input, state: StreamUiState, problem: StartProblem?): Model {
        val status = state.status ?: Status.CONNECTING
        val streaming = status == Status.STREAMING
        val stats = state.stats?.takeIf { streaming }
        val line: Line = problem?.let { problemLine(it, input.cameraPermanentlyDenied) } ?: Line.Session(
            status = status,
            laptopName = state.laptopName ?: input.laptopName,
            fps = stats?.ackedFps?.roundToInt()?.takeIf { it > 0 },
            cameraToggleSupported = state.cameraToggleSupported,
            quality = stats?.jpegQuality,
        )
        val secondary = when {
            StatusText.offersReconnect(status) -> Secondary.RECONNECT
            status == Status.CAMERA_BLOCKED || status == Status.DND_BLOCKED -> Secondary.START_AGAIN
            else -> Secondary.NONE
        }
        return Model(
            status = line,
            showPrimary = true,
            primary = Primary.STOP,
            primaryEnabled = true,
            secondary = secondary,
            showPause = state.userPaused || status in CONNECTED,
            pauseIsResume = state.userPaused,
            showPreview = streaming,
            showPairingSteps = false,
        )
    }

    private fun idle(input: Input, state: StreamUiState, problem: StartProblem?): Model {
        // How the last session ended: this process's final state, else the stored reason.
        val reason = state.stopReason ?: input.lastStopReason
        val line: Line = when {
            problem == StartProblem.NO_CAMERA_PERMISSION || problem == StartProblem.FOREGROUND_NOT_ALLOWED ||
                problem == StartProblem.PAIRING_UNREADABLE_NOW || problem == StartProblem.PAIRING_LOST ->
                problemLine(problem, input.cameraPermanentlyDenied)
            !input.paired -> when (reason) {
                StopReason.PAIR_AGAIN -> Line.Message(R.string.status_pair_again)
                StopReason.CERTIFICATE_CHANGED -> Line.Message(R.string.status_cert_changed)
                else -> Line.Message(R.string.main_not_paired)
            }
            else -> stoppedLine(reason) ?: readyLine(input.laptopName)
        }
        val secondary = if (problem == StartProblem.NO_CAMERA_PERMISSION && input.cameraPermanentlyDenied) Secondary.CAMERA_SETTINGS else Secondary.NONE
        val reconnect = input.paired && problem == null && reason in RECONNECT_AFTER
        return Model(
            status = line,
            showPrimary = input.paired,
            primary = if (reconnect) Primary.RECONNECT else Primary.START,
            primaryEnabled = input.paired && !input.pairingBusy,
            secondary = secondary,
            showPause = false,
            pauseIsResume = false,
            showPreview = false,
            // After a certificate change the pairing is kept (Start scans once more for the
            // pinned laptop), but the way out is pairing again: show how (brief 5.3).
            showPairingSteps = !input.paired || reason == StopReason.CERTIFICATE_CHANGED,
        )
    }

    private fun problemLine(problem: StartProblem, permanentlyDenied: Boolean): Line.Message = when (problem) {
        StartProblem.NOT_PAIRED -> Line.Message(R.string.main_not_paired)
        StartProblem.NO_CAMERA_PERMISSION ->
            Line.Message(if (permanentlyDenied) R.string.main_camera_needed_settings else R.string.main_camera_needed)
        StartProblem.FOREGROUND_NOT_ALLOWED -> Line.Message(R.string.main_start_not_allowed)
        StartProblem.PAIRING_UNREADABLE_NOW -> Line.Message(R.string.main_pairing_unreadable_now)
        StartProblem.PAIRING_LOST -> Line.Message(R.string.main_pairing_lost)
    }

    /** The line for a session that ended on its own (null after the user's own Stop, or none). */
    private fun stoppedLine(reason: StopReason?): Line.Message? = when (reason) {
        null, StopReason.USER -> null
        StopReason.LAPTOP_NOT_FOUND -> Line.Message(R.string.stopped_laptop_not_found)
        StopReason.BUSY_TIMEOUT -> Line.Message(R.string.stopped_busy_timeout)
        StopReason.REPLACED -> Line.Message(R.string.stopped_replaced)
        StopReason.PAIR_AGAIN -> Line.Message(R.string.status_pair_again)
        StopReason.CERTIFICATE_CHANGED -> Line.Message(R.string.status_cert_changed)
        StopReason.CAMERA_FAILED -> Line.Message(R.string.stopped_camera_failed)
    }

    private fun readyLine(laptopName: String?): Line.Message =
        if (laptopName.isNullOrBlank()) Line.Message(R.string.main_ready) else Line.Message(R.string.main_ready_named, listOf(laptopName))
}
