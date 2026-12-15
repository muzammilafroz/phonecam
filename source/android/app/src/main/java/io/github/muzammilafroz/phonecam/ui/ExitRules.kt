package io.github.muzammilafroz.phonecam.ui

/**
 * "Was PhoneCam stopped while it was sending video?" (brief 3.4, 5.2, context.md). Checked once
 * when the app opens. Pure Kotlin (unit-tested): the activity passes in what Android reports.
 *
 * - The "session active" flag is set while a session runs and cleared when it ends cleanly. Set
 *   on launch with no session running = the process was killed during a session. That is all
 *   we know on Android 8–10 and for most OEM battery managers: "PhoneCam was stopped by the
 *   phone" + the Keep running help.
 * - Android 11+ (API 30) also reports the previous process's exit reason
 *   (`ApplicationExitInfo`). REASON_USER_REQUESTED covers the Active apps "Stop" button,
 *   swiping PhoneCam away in Recents and Settings > Force stop: "PhoneCam was stopped (from
 *   Active apps, Recents or Force stop)."
 * - App updates kill the process too. Android 14+ (API 34) says so (REASON_PACKAGE_UPDATED);
 *   on Android 11–13 an update shows up as REASON_USER_REQUESTED with a timestamp no later than
 *   the package's `lastUpdateTime`, so such records are not counted as the user's own stop.
 */
object ExitRules {
    /** `ApplicationExitInfo.REASON_USER_REQUESTED` (API 30). */
    const val REASON_USER_REQUESTED = 10

    /** `ApplicationExitInfo.REASON_PACKAGE_UPDATED` (API 34). */
    const val REASON_PACKAGE_UPDATED = 16

    /** The newest `ApplicationExitInfo` of this app: its reason and timestamp (ms since the epoch). */
    data class ExitRecord(val reason: Int, val timestampMs: Long)

    enum class Notice {
        /** Nothing to say (no session was cut short). */
        NONE,

        /** Killed during a session for another reason (OEM battery manager, low memory, …). */
        BY_PHONE,

        /** The user stopped it from Active apps, Recents or Force stop. */
        BY_USER,

        /** An app update ended the session. */
        BY_UPDATE,
    }

    /**
     * @param sdkInt `Build.VERSION.SDK_INT`.
     * @param sessionFlagSet the stored "session active" flag.
     * @param sessionRunning a session runs in this process right now.
     * @param latestExit the newest exit record (API 30+; null when unknown or unavailable).
     * @param lastUpdateTimeMs `PackageInfo.lastUpdateTime`.
     */
    fun classify(
        sdkInt: Int,
        sessionFlagSet: Boolean,
        sessionRunning: Boolean,
        latestExit: ExitRecord?,
        lastUpdateTimeMs: Long,
    ): Notice {
        if (!sessionFlagSet || sessionRunning) return Notice.NONE
        if (sdkInt >= 30 && latestExit != null) {
            if (sdkInt >= 34 && latestExit.reason == REASON_PACKAGE_UPDATED) return Notice.BY_UPDATE
            if (latestExit.reason == REASON_USER_REQUESTED) {
                // Android 14+ reports updates separately, so USER_REQUESTED is the user there.
                // On 11–13 a record no newer than the last update is the update's own kill.
                return if (sdkInt >= 34 || latestExit.timestampMs > lastUpdateTimeMs) Notice.BY_USER else Notice.BY_UPDATE
            }
        }
        return Notice.BY_PHONE
    }

    /** The message card for [notice], or null for none. */
    fun message(notice: Notice): UiMessage? = when (notice) {
        Notice.NONE -> null
        Notice.BY_PHONE -> UiMessage(UiMessage.Kind.STOPPED_BY_PHONE)
        Notice.BY_USER -> UiMessage(UiMessage.Kind.STOPPED_BY_USER)
        Notice.BY_UPDATE -> UiMessage(UiMessage.Kind.STOPPED_BY_UPDATE)
    }
}
