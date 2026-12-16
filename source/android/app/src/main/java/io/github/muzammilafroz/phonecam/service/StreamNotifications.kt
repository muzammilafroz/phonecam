package io.github.muzammilafroz.phonecam.service

import android.Manifest
import android.app.Notification
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.NotificationChannelCompat
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import io.github.muzammilafroz.phonecam.MainActivity
import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.StreamService
import io.github.muzammilafroz.phonecam.core.control.StopReason

/**
 * PhoneCam's notifications (brief 5.2):
 *
 * - The ongoing foreground-service notification on channel "Camera streaming" (low importance):
 *   the status line, actions Pause/Resume, Switch camera and Stop, tap opens the app, private
 *   on the lock screen with the public text "PhoneCam is sending video". Its delete intent tells
 *   the service the user swiped it away (owner decision: respect the swipe; see
 *   `NotificationGate`).
 * - End-of-session alerts on channel "PhoneCam alerts" (default importance): "PhoneCam stopped:
 *   laptop not found", "PhoneCam: pair again", "Another PhoneCam session took over", ….
 *   Tapping one opens the app with [StreamService.EXTRA_STOP_REASON]; they cancel themselves.
 *
 * Every PendingIntent is explicit (our own service or activity) and immutable. There are no
 * broadcast receivers: notification actions are service intents.
 */
class StreamNotifications(private val context: Context) {
    private val manager = NotificationManagerCompat.from(context)

    /** Creates (or updates) both channels. Cheap and idempotent. */
    fun createChannels() {
        manager.createNotificationChannelsCompat(
            listOf(
                NotificationChannelCompat.Builder(CHANNEL_STREAMING, NotificationManagerCompat.IMPORTANCE_LOW)
                    .setName(context.getString(R.string.channel_streaming_name))
                    .setDescription(context.getString(R.string.channel_streaming_description))
                    .setShowBadge(false)
                    .build(),
                NotificationChannelCompat.Builder(CHANNEL_ALERTS, NotificationManagerCompat.IMPORTANCE_DEFAULT)
                    .setName(context.getString(R.string.channel_alerts_name))
                    .setDescription(context.getString(R.string.channel_alerts_description))
                    .build(),
            ),
        )
    }

    /**
     * True if posted notifications are visible: notifications enabled for the app and, on
     * Android 13+, POST_NOTIFICATIONS granted. (The service runs either way.)
     */
    fun canPost(): Boolean {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            return false
        }
        return manager.areNotificationsEnabled()
    }

    /**
     * The ongoing notification showing the status line [text] (the header already says
     * "PhoneCam"; long lines expand). [userPaused] picks the Pause or Resume action;
     * [canSwitchCamera] adds "Switch camera".
     */
    fun ongoing(text: String, userPaused: Boolean, canSwitchCamera: Boolean): Notification {
        val public = NotificationCompat.Builder(context, CHANNEL_STREAMING)
            .setSmallIcon(R.drawable.ic_stat_phonecam)
            .setContentTitle(context.getString(R.string.notification_public_text))
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setShowWhen(false)
            .build()
        val builder = NotificationCompat.Builder(context, CHANNEL_STREAMING)
            .setSmallIcon(R.drawable.ic_stat_phonecam)
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setOngoing(true) // the locked-phone / "Clear all" protection only applies to ongoing ones
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setShowWhen(false)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setPublicVersion(public)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setContentIntent(openApp(null))
            .setDeleteIntent(serviceIntent(StreamService.ACTION_NOTIFICATION_DISMISSED, REQUEST_DISMISSED))
        if (userPaused) {
            builder.addAction(R.drawable.ic_action_resume, context.getString(R.string.action_resume), serviceIntent(StreamService.ACTION_RESUME, REQUEST_RESUME))
        } else {
            builder.addAction(R.drawable.ic_action_pause, context.getString(R.string.action_pause), serviceIntent(StreamService.ACTION_PAUSE, REQUEST_PAUSE))
        }
        if (canSwitchCamera) {
            builder.addAction(
                R.drawable.ic_action_switch_camera,
                context.getString(R.string.action_switch_camera),
                serviceIntent(StreamService.ACTION_SWITCH_CAMERA, REQUEST_SWITCH),
            )
        }
        builder.addAction(R.drawable.ic_action_stop, context.getString(R.string.action_stop), serviceIntent(StreamService.ACTION_STOP, REQUEST_STOP))
        return builder.build()
    }

    /** Re-posts the ongoing notification (same id as the foreground service's). */
    fun postOngoing(notification: Notification) = post(ID_ONGOING, notification)

    /** Posts the end-of-session alert for [reason] (nothing for a user stop). */
    fun postAlert(reason: StopReason) {
        val titleRes = StatusText.alertTitleRes(reason) ?: return
        val text = StatusText.alertTextRes(reason)?.let { context.getString(it) }
        val builder = NotificationCompat.Builder(context, CHANNEL_ALERTS)
            .setSmallIcon(R.drawable.ic_stat_phonecam)
            .setContentTitle(context.getString(titleRes))
            .setAutoCancel(true)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setContentIntent(openApp(reason))
        if (text != null) builder.setContentText(text).setStyle(NotificationCompat.BigTextStyle().bigText(text))
        post(ID_ALERT, builder.build())
    }

    /** Removes an earlier end-of-session alert (a new session started). */
    fun cancelAlert() = manager.cancel(ID_ALERT)

    private fun post(id: Int, notification: Notification) {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            return // optional permission (brief 5.6): the service keeps running without it
        }
        try {
            manager.notify(id, notification)
        } catch (_: SecurityException) {
            // Revoked between the check and the call: nothing to show.
        }
    }

    private fun serviceIntent(action: String, requestCode: Int): PendingIntent {
        val intent = Intent(context, StreamService::class.java).setAction(action)
        return PendingIntent.getService(context, requestCode, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    private fun openApp(reason: StopReason?): PendingIntent {
        val intent = Intent(context, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        if (reason != null) intent.putExtra(StreamService.EXTRA_STOP_REASON, reason.name)
        val requestCode = if (reason == null) REQUEST_OPEN else REQUEST_OPEN_ALERT + reason.ordinal
        return PendingIntent.getActivity(context, requestCode, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    companion object {
        const val CHANNEL_STREAMING = "streaming"
        const val CHANNEL_ALERTS = "alerts"

        /** The foreground service's notification. */
        const val ID_ONGOING = 1

        /** The end-of-session alert. */
        const val ID_ALERT = 2

        private const val REQUEST_OPEN = 1
        private const val REQUEST_PAUSE = 2
        private const val REQUEST_RESUME = 3
        private const val REQUEST_SWITCH = 4
        private const val REQUEST_STOP = 5
        private const val REQUEST_DISMISSED = 6
        private const val REQUEST_OPEN_ALERT = 100
    }
}
