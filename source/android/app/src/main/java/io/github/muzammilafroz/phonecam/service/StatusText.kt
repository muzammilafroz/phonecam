package io.github.muzammilafroz.phonecam.service

import android.content.res.Resources
import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.control.Status
import io.github.muzammilafroz.phonecam.core.control.StopReason

/**
 * Plain-English text for each streaming state: the notification lines of brief 5.2 and the end-
 * of-session alerts. The activity may use [line] for its status line too. The `*Res` functions
 * are pure (unit-tested); [line] formats with the resources.
 */
object StatusText {

    /** The string resource for [status] (STREAMING is formatted by [line] with name and fps). */
    @StringRes
    fun messageRes(status: Status, cameraToggleSupported: Boolean): Int = when (status) {
        Status.CONNECTING -> R.string.status_connecting
        Status.CAMERA_STARTING -> R.string.status_camera_starting
        Status.STREAMING -> R.string.status_streaming
        Status.USER_PAUSED -> R.string.status_user_paused
        Status.CAMERA_IN_USE -> R.string.status_camera_in_use
        Status.CAMERA_RETRYING -> R.string.status_camera_retrying
        Status.CAMERA_BLOCKED -> if (cameraToggleSupported) R.string.status_camera_blocked_toggle else R.string.status_camera_blocked
        Status.CAMERA_TOGGLE_OFF -> R.string.status_camera_toggle_off
        Status.DND_BLOCKED -> R.string.status_dnd_blocked
        Status.WAITING_FOR_LAPTOP -> R.string.status_waiting_for_laptop
        Status.LAPTOP_NOT_FOUND -> R.string.status_laptop_not_found
        Status.LAPTOP_QUIT -> R.string.status_laptop_quit
        Status.BUSY -> R.string.status_busy
        Status.REPLACED -> R.string.status_replaced
        Status.PAIR_AGAIN -> R.string.status_pair_again
        Status.CERT_CHANGED -> R.string.status_cert_changed
        Status.CAMERA_FAILED -> R.string.status_camera_failed
        Status.STOPPED -> R.string.status_stopped
    }

    /**
     * The status line: "Sending camera to <laptop> · 28 fps", "Paused", "Connecting…", ….
     * [fps] is shown only while streaming (null = not known yet).
     */
    fun line(res: Resources, status: Status, laptopName: String?, fps: Int?, cameraToggleSupported: Boolean): String {
        if (status == Status.STREAMING) {
            val name = laptopName?.takeIf { it.isNotBlank() } ?: res.getString(R.string.the_laptop)
            return if (fps != null) {
                res.getString(R.string.status_streaming_fps, name, fps)
            } else {
                res.getString(R.string.status_streaming, name)
            }
        }
        return res.getString(messageRes(status, cameraToggleSupported))
    }

    /**
     * The main screen's resource for [status] where its wording differs from the notification
     * (brief 5.6 status line: "Laptop not reachable (Reconnect)"); STREAMING is formatted by
     * [screenLine].
     */
    @StringRes
    fun screenMessageRes(status: Status, cameraToggleSupported: Boolean): Int = when (status) {
        Status.WAITING_FOR_LAPTOP -> R.string.main_laptop_not_reachable
        Status.STREAMING -> R.string.main_connected
        else -> messageRes(status, cameraToggleSupported)
    }

    /**
     * The main screen's status line (brief 5.6): "Connected to <laptop> · 28 fps · quality 72%"
     * while streaming ([fps] and [quality] null while unknown), "Laptop not reachable", and
     * otherwise the same text as the notification.
     */
    fun screenLine(res: Resources, status: Status, laptopName: String?, fps: Int?, quality: Int?, cameraToggleSupported: Boolean): String {
        if (status == Status.STREAMING) {
            val name = laptopName?.takeIf { it.isNotBlank() } ?: res.getString(R.string.the_laptop)
            return if (fps != null && quality != null) {
                res.getString(R.string.main_connected_fps_quality, name, fps, quality)
            } else {
                res.getString(R.string.main_connected, name)
            }
        }
        return res.getString(screenMessageRes(status, cameraToggleSupported))
    }

    /** True where the app offers **Reconnect** (brief 4.3, 5.6). */
    fun offersReconnect(status: Status?): Boolean = when (status) {
        Status.WAITING_FOR_LAPTOP, Status.LAPTOP_NOT_FOUND, Status.LAPTOP_QUIT, Status.BUSY, Status.REPLACED -> true
        else -> false
    }

    /** The title of the end-of-session alert for [reason], or null for none (the user stopped). */
    @StringRes
    fun alertTitleRes(reason: StopReason): Int? = when (reason) {
        StopReason.USER -> null
        StopReason.LAPTOP_NOT_FOUND -> R.string.alert_laptop_not_found_title
        StopReason.BUSY_TIMEOUT -> R.string.alert_busy_timeout_title
        StopReason.REPLACED -> R.string.alert_replaced_title
        StopReason.PAIR_AGAIN -> R.string.alert_pair_again_title
        StopReason.CERTIFICATE_CHANGED -> R.string.alert_cert_changed_title
        StopReason.CAMERA_FAILED -> R.string.alert_camera_failed_title
    }

    /** The text of the end-of-session alert for [reason], or null for none. */
    @StringRes
    fun alertTextRes(reason: StopReason): Int? = when (reason) {
        StopReason.USER -> null
        StopReason.LAPTOP_NOT_FOUND -> R.string.alert_laptop_not_found_text
        StopReason.BUSY_TIMEOUT -> R.string.alert_busy_timeout_text
        StopReason.REPLACED -> R.string.alert_replaced_text
        StopReason.PAIR_AGAIN -> R.string.alert_pair_again_text
        StopReason.CERTIFICATE_CHANGED -> R.string.alert_cert_changed_text
        StopReason.CAMERA_FAILED -> R.string.alert_camera_failed_text
    }
}
